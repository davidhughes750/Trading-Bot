#!/usr/bin/env python3
"""Real-time Web GUI Dashboard for the Trading 212 Automated Trading Bot.

Reads live bot state from:
- `logs/t212_state.json`       (open positions, entry prices, SL/TP, trailing stops)
- `logs/recommendations.json`  (25-stock quantitative screener rankings & theses)
- `logs/trading_bot.log`       (live portfolio equity, drawdown, and execution events)

Can be run standalone while `main.py` is running:
    python dashboard.py            # Serves live dashboard at http://127.0.0.1:8050
Or started automatically in the background by `main.py`.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import socket
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from pathlib import Path
from typing import Any, Dict, List, Optional

from bot import __version__
from bot.config import Config
from bot.market_calendar import (
    holiday_name,
    is_early_close,
    is_trading_day,
    market_close_minute,
    next_trading_day,
)

logger = logging.getLogger(__name__)

PORTFOLIO_LINE_RE = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?"
    r"Total Equity=[^0-9]*(?P<equity>[0-9.]+)\s*\|\s*"
    r"Free Cash=[^0-9]*(?P<cash>[0-9.]+)\s*\|\s*"
    r"Open Positions=(?P<open>\d+)/(?P<max_open>\d+)\s*\|\s*"
    r"24h DD=(?P<dd>[0-9.]+)%"
)


_LONG_TERM_CACHE: Dict[str, Any] = {"key": None, "value": None}


def read_tail_lines(path: Path, max_lines: int, bytes_per_line: int = 260) -> List[str]:
    """Last `max_lines` lines of a text file, reading only the end of it.

    The bot's log is several megabytes and the dashboard refreshes every few seconds, so reading it
    whole on every request wasted memory on a small container. A partial first line is dropped.
    """
    size = path.stat().st_size
    start = max(0, size - max_lines * bytes_per_line)
    with path.open("rb") as fh:
        fh.seek(start)
        data = fh.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines[-max_lines:]


def _thin(points: List[Any], max_points: int) -> List[Any]:
    if len(points) <= max_points:
        return points
    step = len(points) / float(max_points)
    picked = [points[int(i * step)] for i in range(max_points)]
    if picked[-1] is not points[-1]:
        picked.append(points[-1])
    return picked


_CHART_CACHE: Dict[str, Any] = {}
_CHART_LOCK = threading.Lock()
CHART_CACHE_SEC = 60
CHART_MAX_BARS = 200


_EXT_CACHE: Dict[str, Any] = {}
EXT_CACHE_SEC = 60


def _parse_extended_quote(info: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pre-market / after-hours price from a Yahoo `info` dict, or None during regular hours.

    The bot's candles cover regular hours only, so overnight gaps (earnings, news) are invisible in
    the chart. This is shown beside it so a frozen "strong buy" cannot be mistaken for current.
    """
    state = str(info.get("marketState") or "").upper()
    regular = info.get("regularMarketPrice")
    if state.startswith("PRE"):
        price, label = info.get("preMarketPrice"), "Pre-market"
    elif state.startswith("POST") or state == "CLOSED":
        price, label = info.get("postMarketPrice"), "After-hours"
    else:
        return None
    try:
        price, regular = float(price), float(regular)
    except (TypeError, ValueError):
        return None
    if price <= 0 or regular <= 0:
        return None
    return {"label": label, "price": round(price, 4), "change_pct": round((price / regular - 1.0) * 100.0, 2)}


def _fetch_yf_info(yf_symbol: str) -> Dict[str, Any]:
    import yfinance as yf

    return yf.Ticker(yf_symbol).info or {}


def _fetch_yf_prepost(yf_symbol: str, interval: str) -> Any:
    import yfinance as yf

    return yf.Ticker(yf_symbol).history(period="5d", interval=interval, prepost=True)


def _parse_extended_bars(hist: Any, after_ts: Any, max_bars: int = 24) -> List[Dict[str, Any]]:
    """Bars that came after the last regular-hours bar (pre-market / after-hours), newest `max_bars`.

    For drawing only: the bot's indicators and decisions never see these thin-volume bars.
    """
    if hist is None or len(hist) == 0:
        return []
    out: List[Dict[str, Any]] = []
    for ts, row in hist.iterrows():
        if after_ts is not None and ts <= after_ts:
            continue
        try:
            o, h, l, c = (float(row[k]) for k in ("Open", "High", "Low", "Close"))
        except (TypeError, ValueError, KeyError):
            continue
        if any(v != v or v <= 0 for v in (o, h, l, c)):
            continue
        out.append({"t": ts.isoformat(), "o": round(o, 4), "h": round(h, 4), "l": round(l, 4), "c": round(c, 4),
                    "v": round(float(row.get("Volume") or 0.0), 0)})
    return out[-max_bars:]


def _extended_hours_bars(dh: Any, cfg: Config, symbol: str, after_ts: Any) -> List[Dict[str, Any]]:
    """Cached extended-hours bars for a US symbol; empty on any failure."""
    key = f"{symbol}|bars"
    now = time.monotonic()
    with _CHART_LOCK:
        cached = _EXT_CACHE.get(key)
    if cached and now - cached[0] < EXT_CACHE_SEC:
        return cached[1]
    try:
        bars = _parse_extended_bars(
            _fetch_yf_prepost(dh.resolve_ticker_pair(symbol)[1], cfg.timeframe.lower()), after_ts
        )
    except Exception:
        bars = []
    with _CHART_LOCK:
        _EXT_CACHE[key] = (now, bars)
    return bars


def _extended_hours_quote(dh: Any, symbol: str) -> Optional[Dict[str, Any]]:
    """Cached extended-hours quote for a US symbol (UK feeds carry none); None on any failure."""
    if symbol.endswith("_UK_EQ"):
        return None
    now = time.monotonic()
    with _CHART_LOCK:
        cached = _EXT_CACHE.get(symbol)
    if cached and now - cached[0] < EXT_CACHE_SEC:
        return cached[1]
    try:
        quote = _parse_extended_quote(_fetch_yf_info(dh.resolve_ticker_pair(symbol)[1]))
    except Exception:
        quote = None
    with _CHART_LOCK:
        _EXT_CACHE[symbol] = (now, quote)
    return quote


class ChartSymbolNotAllowed(KeyError):
    """Raised when a chart is requested for a symbol the bot neither scans nor holds."""


def build_mobile_chart(config: Optional[Config], symbol: str, bars: int = 130) -> Dict[str, Any]:
    """Recent candles + EMAs for one symbol, plus the screener's view and any open position.

    Only symbols in the bot's scan universe or open positions are served, so the endpoint
    can't be used to look up arbitrary tickers. Results are cached for a minute per symbol.
    """
    from bot.data_handler import DataHandler
    from bot.screener import StockScreener
    from bot.strategy_engine import StrategyEngine

    cfg = config or Config.from_env()
    dh = DataHandler(cfg)
    symbol = str(symbol or "").strip()

    state: Dict[str, Any] = {}
    try:
        state = json.loads(Path(cfg.state_file).read_text(encoding="utf-8"))
    except Exception:
        pass
    held = state.get("positions") or {}
    universe = {
        dh.resolve_ticker_pair(s)[0] for s in StockScreener(cfg, dh, StrategyEngine(cfg)).get_scan_universe()
    }
    if symbol not in universe and symbol not in held:
        raise ChartSymbolNotAllowed(symbol)

    bars = max(10, min(int(bars), CHART_MAX_BARS))
    now = time.monotonic()
    with _CHART_LOCK:
        cached = _CHART_CACHE.get(symbol)
    if cached and now - cached[0] < CHART_CACHE_SEC:
        df = cached[1]
    else:
        df = dh.fetch_closed_ohlcv(symbol, limit=CHART_MAX_BARS)
        with _CHART_LOCK:
            _CHART_CACHE[symbol] = (now, df)
    tail = df.tail(bars)

    def _f(v: Any, nd: int = 4) -> Optional[float]:
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return None if x != x else round(x, nd)

    rec: Dict[str, Any] = {}
    try:
        recs = json.loads(Path("logs/recommendations.json").read_text(encoding="utf-8")).get("recommendations") or []
        found = next((r for r in recs if r.get("symbol") == symbol), None)
        if found:
            rec = {k: found.get(k) for k in (
                "rank", "rating", "score", "actionable", "rsi", "rvol", "roc_10_pct", "atr", "blocker",
                "thesis", "suggested_stop_loss", "suggested_take_profit", "close_price",
            )}
    except Exception:
        pass
    pos = held.get(symbol) or {}
    extended = _extended_hours_quote(dh, symbol)
    # Only outside regular hours: during the session the bars after the last closed one are the forming candle.
    ext_bars = _extended_hours_bars(dh, cfg, symbol, df["timestamp"].iloc[-1]) if extended and len(df) else []

    return {
        "symbol": symbol,
        "timeframe": cfg.timeframe,
        "price_currency": "£" if symbol.endswith("_UK_EQ") else "$",
        "bars": [
            {
                "t": row["timestamp"].isoformat(),
                "o": _f(row["open"]), "h": _f(row["high"]), "l": _f(row["low"]), "c": _f(row["close"]),
                "v": _f(row["volume"], 0), "e1": _f(row.get("ema_fast")), "e2": _f(row.get("ema_slow")),
            }
            for _, row in tail.iterrows()
        ],
        "rsi": _f(tail["rsi"].iloc[-1], 1) if "rsi" in tail and len(tail) else None,
        "screener": rec,
        "position": (
            {**{k: pos.get(k) for k in ("entry_price", "stop_loss", "take_profit")},
             "strategy": (pos.get("entry_context") or {}).get("strategy") or "intraday"}
            if pos else None
        ),
        "extended": extended,
        "ext_bars": ext_bars,
    }


# Sector groupings for the allocation donut. These mirror the lists in web/static/js/dashboard.js
# (renderAllocation) so the phone page and the desktop page classify holdings the same way.
_ALLOC_CRYPTO = {"COIN_US_EQ", "MSTR_US_EQ", "MARA_US_EQ", "RIOT_US_EQ", "CLSK_US_EQ", "HOOD_US_EQ"}
_ALLOC_QUANTUM_DEFENSE = {"IONQ_US_EQ", "RGTI_US_EQ", "QBTS_US_EQ", "CRWD_US_EQ", "PANW_US_EQ", "AXON_US_EQ"}
_ALLOC_SPACE_ENERGY = {"RKLB_US_EQ", "ASTS_US_EQ", "LUNR_US_EQ", "OKLO_US_EQ", "CCJ_US_EQ", "VST_US_EQ", "CEG_US_EQ"}
_ALLOC_COLORS = {
    "UK 3x ETPs": "#30d158",
    "Crypto & High Beta": "#ff9500",
    "Cyber, Quantum & Defense": "#af52de",
    "Space & Energy": "#ffcc00",
    "US Growth & Tech": "#0071e3",
    "Cash": "rgba(142,142,147,0.45)",
}


def idle_intraday_gates(cfg: Config, gates: List[Dict[str, Any]], top_pick: Optional[str]) -> List[Dict[str, Any]]:
    """Gates 3 (regime) and 4 (closest candidate) only decide intraday entries.

    With intraday entries switched off the regime is never checked and screener picks are never bought, so the
    gates must say so instead of showing a stale default regime or calling a pick "actionable".
    """
    if cfg.enable_intraday_entries:
        return gates
    out = [dict(g) for g in gates]
    for g in out:
        title = str(g.get("title", ""))
        if title.startswith("Gate 3"):
            g.update(
                status="NOT USED",
                badge="AMBER",
                detail=(
                    f"Only the intraday strategy checks the {cfg.market_benchmark_symbol} regime, and it is switched off. "
                    "The gap-rebound and swing sleeves follow their own rules."
                ),
            )
        elif title.startswith("Gate 4"):
            g.update(
                status="INTRADAY ENTRIES OFF",
                badge="AMBER",
                detail=(
                    (f"Top screener pick: {top_pick}. " if top_pick else "")
                    + "Shown for information only: the intraday strategy is switched off, so nothing is bought from "
                    "screener scores."
                ),
            )
    return out


def build_allocation(positions: List[Dict[str, Any]], free_cash: float) -> Dict[str, Any]:
    """Split holdings and cash into sector slices (values in account currency)."""
    slices = {name: {"name": name, "color": color, "value": 0.0, "items": []} for name, color in _ALLOC_COLORS.items()}
    slices["Cash"]["value"] = max(0.0, float(free_cash or 0.0))
    for p in positions:
        sym = str(p.get("symbol") or "")
        if sym.endswith("_UK_EQ"):
            name = "UK 3x ETPs"
        elif sym in _ALLOC_CRYPTO:
            name = "Crypto & High Beta"
        elif sym in _ALLOC_QUANTUM_DEFENSE:
            name = "Cyber, Quantum & Defense"
        elif sym in _ALLOC_SPACE_ENERGY:
            name = "Space & Energy"
        else:
            name = "US Growth & Tech"
        slices[name]["value"] += float(p.get("notional") or 0.0)
        slices[name]["items"].append(sym.replace("_US_EQ", "").replace("_UK_EQ", ".L"))
    live = [dict(sl, value=round(sl["value"], 2)) for sl in slices.values() if sl["value"] > 0]
    clustered = next(
        (f"{len(sl['items'])} in {sl['name']}" for sl in live if sl["name"] not in ("Cash", "UK 3x ETPs") and len(sl["items"]) >= 2),
        None,
    )
    return {"slices": live, "total": round(sum(sl["value"] for sl in live), 2), "clustered": clustered}


def build_mobile_snapshot(config: Optional[Config] = None) -> Dict[str, Any]:
    """Compact snapshot for the phone page (/m): roughly a tenth of /api/status.

    Carries the data behind every phone chart (intraday equity, position price paths, closed-trade
    paths, R-multiple histogram, allocation, screener sparklines) but drops candles, logs and AI text.
    """
    d = build_dashboard_snapshot(config)
    lt = d.get("long_term") or {}
    journal = dict(lt.get("journal") or {})
    journal["cumulative"] = [
        {"ts": c.get("ts"), "cum_pnl": c.get("cum_pnl")} for c in _thin(journal.get("cumulative") or [], 120)
    ]
    journal["weekly"] = (journal.get("weekly") or [])[:4]
    equity = lt.get("equity") or {}
    si = d.get("session_info") or {}

    pos_keys = (
        "symbol", "side", "quantity", "entry_price", "current_price", "stop_loss", "initial_stop_loss",
        "take_profit", "trailing_active", "unrealized_pnl", "pnl_pct", "r_multiple", "notional", "opened_at",
        "highest_price", "lowest_price", "strategy", "exit_after", "sleeve", "sleeve_label", "exit_note", "stop_note",
    )
    trade_keys = (
        "symbol", "net_pnl", "pnl_pct", "r_multiple", "reason", "closed_at", "held_minutes", "outcome_tag",
        "entry_price", "exit_price",
    )
    pick_keys = ("rank", "symbol", "rating", "score", "close_price", "actionable", "rsi", "rvol", "roc_10_pct")
    session_keys = ("state", "badge", "detail", "is_open", "next_open_str")

    def _trade(t: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: t.get(k) for k in trade_keys}
        prices = [
            round(float(pt["price"]), 4)
            for pt in (t.get("price_history") or [])
            if isinstance(pt, dict) and pt.get("price") is not None
        ]
        out["path"] = _thin(prices, 16)
        return out

    positions = d.get("positions") or []
    recs = (d.get("screener") or {}).get("recommendations") or []

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "version": d.get("version"),
        "execution_mode": d.get("execution_mode"),
        "account_currency_symbol": d.get("account_currency_symbol", ""),
        "activity": d.get("activity") or {},
        "market_session": {k: (d.get("market_session") or {}).get(k) for k in session_keys},
        "uk_market_session": {k: (d.get("uk_market_session") or {}).get(k) for k in session_keys},
        "portfolio": d.get("portfolio") or {},
        "session_info": {
            k: si.get(k)
            for k in ("day_pnl", "day_pnl_pct", "start_equity", "day_high", "day_low", "total_session_minutes",
                      "target_date", "is_current_day")
        },
        "equity_today": {
            "session": [
                {"m": p.get("session_min"), "e": p.get("equity"), "t": p.get("time_et")}
                for p in _thin(d.get("equity_history") or [], 150)
            ],
            "h24": [{"ts": p.get("timestamp"), "e": p.get("equity")} for p in _thin(d.get("equity_history_24h") or [], 120)],
        },
        "positions": [
            {**{k: p.get(k) for k in pos_keys}, "price_history": _thin(p.get("price_history") or [], 40)}
            for p in positions
        ],
        "allocation": build_allocation(positions, (d.get("portfolio") or {}).get("free_cash") or 0.0),
        "closed_trades": [_trade(t) for t in (d.get("closed_trades") or [])[:10]],
        "long_term": {
            "journal": journal,
            "equity": {"series": _thin(equity.get("series") or [], 150), "stats": equity.get("stats") or {}},
        },
        "picks": [
            {**{k: r.get(k) for k in pick_keys}, "blocker": str(r.get("blocker") or "")[:110], "spark": r.get("sparkline") or []}
            for r in recs
        ],
        "cooldowns": d.get("cooldowns") or [],
        "rules": d.get("rules") or {},
        "screener_generated_at": (d.get("screener") or {}).get("generated_at"),
    }


def build_long_term_performance(logs_dir: Path) -> Dict[str, Any]:
    """All-time equity history and journal stats, recomputed only when the files change."""
    from bot.analysis import journal_performance
    from bot.equity_history import downsample, drawdown_stats, load_equity_history
    from bot.utils import read_jsonl

    journal_path = logs_dir / "trade_journal.jsonl"
    equity_path = logs_dir / "equity_history.jsonl"
    key = tuple(
        (f.stat().st_mtime, f.stat().st_size) if f.exists() else None for f in (journal_path, equity_path)
    )
    if _LONG_TERM_CACHE["key"] == key and _LONG_TERM_CACHE["value"] is not None:
        return _LONG_TERM_CACHE["value"]

    points = load_equity_history(equity_path)
    value = {
        "journal": journal_performance(read_jsonl(journal_path)),
        "equity": {
            "series": [{"ts": p["ts"], "equity": p["equity"]} for p in downsample(points, 400)],
            "stats": drawdown_stats(points),
        },
    }
    _LONG_TERM_CACHE.update(key=key, value=value)
    return value


def _swing_label(strategy: str) -> str:
    from bot import swing_sleeves as sw

    return sw.LABELS.get(strategy, strategy)


def sleeve_info(entry_context: Optional[Dict[str, Any]], cfg: Config) -> Dict[str, Any]:
    """How a position's strategy exits, in words, for the position cards (empty label = an intraday trade)."""
    from bot import swing_sleeves as sw

    ctx = entry_context or {}
    strategy = str(ctx.get("strategy") or "intraday")
    if strategy == "gap_rebound":
        label, note = "Gap rebound", f"Sells at the close {ctx.get('exit_after') or 'of its exit day'}"
        stop_note = "fixed hard stop, no trailing"
    elif strategy == sw.MOMENTUM:
        label, note = sw.LABELS[strategy], f"Sells when it leaves the top {cfg.swing_slots} (re-picked weekly)"
        stop_note = "wide safety stop only, no trailing"
    elif strategy == sw.BREAKOUT:
        label, note = sw.LABELS[strategy], f"Sells after a close at a {sw.BREAKOUT_LOW_DAYS}-day low"
        stop_note = "wide safety stop only, no trailing"
    elif strategy == sw.DIP:
        until = ctx.get("max_hold_until")
        label = sw.LABELS[strategy]
        note = f"Sells after a close above its {sw.DIP_EXIT_SMA_DAYS}-day average" + (f", or on {until}" if until else "")
        stop_note = "wide safety stop only, no trailing"
    else:
        return {"strategy": strategy, "sleeve": False, "sleeve_label": "", "exit_note": "", "stop_note": ""}
    if ctx.get("exit_pending"):
        note = "Selling at the next attempt"
    return {"strategy": strategy, "sleeve": True, "sleeve_label": label, "exit_note": note, "stop_note": stop_note}


def build_rules(cfg: Config, recommendations: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The live rules and limits, straight from the config, so the pages never quote hard-coded numbers."""
    us = sum(1 for r in recommendations if not str(r.get("symbol", "")).endswith("_UK_EQ"))
    sl, tp = float(cfg.stop_loss_atr_mult), float(cfg.take_profit_atr_mult)
    return {
        "stop_loss_atr_mult": sl,
        "take_profit_atr_mult": tp,
        "reward_risk": round(tp / sl, 2) if sl > 0 else None,
        "risk_per_trade_pct": round(cfg.risk_per_trade_pct * 100.0, 2),
        "max_position_exposure_pct": round(cfg.max_position_exposure_pct * 100.0, 1),
        "max_open_positions": cfg.max_open_positions,
        "max_us_positions": cfg.max_us_positions,
        "max_uk_positions": cfg.max_uk_positions,
        "uk_sleeve_enabled": bool(cfg.enable_uk_etp_sleeve),
        "intraday_entries_enabled": bool(cfg.enable_intraday_entries),
        "gap_rebound_enabled": bool(cfg.enable_gap_rebound),
        "gap_rebound_max_positions": cfg.gap_rebound_max_positions,
        "swing_sleeves": [
            {"strategy": s, "label": _swing_label(s), "slots": cfg.swing_slots} for s in cfg.enabled_swing_sleeves
        ],
        "swing_position_pct": round(cfg.swing_position_pct * 100.0, 2),
        "total_position_capacity": cfg.total_position_capacity,
        "circuit_breaker_pct": round(cfg.max_daily_drawdown_pct * 100.0, 2),
        "circuit_breaker_cooldown_hours": cfg.circuit_breaker_cooldown_hours,
        "trailing_activate_r": cfg.trailing_stop_activate_r,
        "trailing_start_r": cfg.trailing_stop_start_r,
        "trailing_atr_mult": cfg.trailing_stop_atr_mult,
        "min_score": cfg.min_recommendation_score,
        "min_rvol_for_entry": cfg.min_rvol_for_entry,
        "fx_fee_leg_pct": round(cfg.fx_fee_rate * 100.0, 3),
        "cooldown_minutes": cfg.cooldown_minutes_after_loss,
        "benchmark": cfg.market_benchmark_symbol,
        "ai_enabled": bool(cfg.enable_ai_manager),
        "ai_rotation": bool(cfg.enable_ai_manager and cfg.ai_slot_rotation_enabled),
        "opening_bell_minutes": cfg.skip_opening_minutes,
        "eod_flat_minutes": cfg.eod_flat_minutes_before_close,
        "eod_hold_min_r": cfg.eod_hold_min_r,
        "universe": {"us": us, "uk": len(recommendations) - us, "total": len(recommendations)},
        "timeframe": cfg.timeframe,
    }


def build_dashboard_snapshot(config: Optional[Config] = None) -> Dict[str, Any]:
    """Aggregate live telemetry from state files and log stream into a JSON payload."""
    cfg = config or Config.from_env()
    state_path = Path(cfg.state_file)
    rec_path = Path("logs/recommendations.json")
    log_path = Path(cfg.log_file)

    # 1. Load open positions & realized PnL from state file
    state_data: Dict[str, Any] = {}
    if state_path.exists():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state_data = {}

    positions_map: Dict[str, Any] = state_data.get("positions", {})
    realized_pnl = float(state_data.get("realized_pnl", 0.0))
    realized_pnl_today = 0.0
    try:
        from zoneinfo import ZoneInfo

        _et = ZoneInfo("America/New_York")
        _today_et = datetime.now(_et).date()
        for _t in state_data.get("closed_trades") or []:
            _closed = datetime.fromisoformat(str(_t.get("closed_at")).replace("Z", "+00:00"))
            if _closed.tzinfo is None:
                _closed = _closed.replace(tzinfo=timezone.utc)
            if _closed.astimezone(_et).date() == _today_et:
                realized_pnl_today += float(_t.get("net_pnl") or 0.0)
    except Exception:
        pass

    # 2. Load the screener recommendations
    rec_data: Dict[str, Any] = {}
    if rec_path.exists():
        try:
            rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
        except Exception:
            rec_data = {}

    recommendations: List[Dict[str, Any]] = rec_data.get("recommendations", [])
    price_by_symbol: Dict[str, float] = {
        str(r["symbol"]): float(r["close_price"])
        for r in recommendations
        if "symbol" in r and "close_price" in r
    }
    candles_by_symbol: Dict[str, List[Dict[str, Any]]] = {
        str(r["symbol"]): list(r.get("candles") or [])
        for r in recommendations
        if "symbol" in r
    }

    # 3. Parse recent log lines and latest portfolio heartbeat
    recent_logs: List[Dict[str, str]] = []
    latest_equity = cfg.paper_initial_equity
    latest_cash = cfg.paper_initial_equity
    latest_dd_pct = 0.0
    last_heartbeat_ts = "Waiting for bot tick..."
    bot_mode = cfg.execution_mode.upper()
    equity_history: List[Dict[str, Any]] = []
    equity_history_24h: List[Dict[str, Any]] = []
    session_info: Dict[str, Any] = {}

    if log_path.exists():
        try:
            lines = read_tail_lines(log_path, 12000)
            scan_lines = lines[-12000:] if len(lines) > 12000 else lines
            all_records: List[Dict[str, Any]] = []
            for line in scan_lines:
                if "Total Equity=" in line:
                    m = PORTFOLIO_LINE_RE.search(line)
                    if m:
                        all_records.append(
                            {
                                "ts": m.group("ts"),
                                "equity": float(m.group("equity")),
                                "cash": float(m.group("cash")),
                                "dd": float(m.group("dd")),
                            }
                        )

            if all_records:
                last_rec = all_records[-1]
                last_heartbeat_ts = last_rec["ts"]
                latest_equity = last_rec["equity"]
                latest_cash = last_rec["cash"]
                latest_dd_pct = last_rec["dd"]

                et_tz = ZoneInfo("America/New_York")
                now_et = datetime.now(et_tz)
                today_et_date = now_et.date()

                converted_records: List[Dict[str, Any]] = []
                for r in all_records:
                    try:
                        dt_utc = datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        dt_et = dt_utc.astimezone(et_tz)
                        converted_records.append(
                            {
                                "dt_et": dt_et,
                                "ts": r["ts"],
                                "equity": r["equity"],
                                "cash": r["cash"],
                                "dd": r["dd"],
                            }
                        )
                    except Exception:
                        continue

                # Determine target trading session date (today in ET, or most recent date in logs)
                available_dates = {r["dt_et"].date() for r in converted_records}
                target_date = today_et_date if today_et_date in available_dates else (max(available_dates) if available_dates else today_et_date)

                close_min = market_close_minute(target_date) if is_trading_day(target_date) else 960
                open_min = 570  # 09:30 ET
                session_total_mins = max(60, close_min - open_min)

                # Find opening anchor (equity right at or before 09:30 ET)
                anchor_equity = latest_equity
                session_raw_points: List[Dict[str, Any]] = []
                for r in converted_records:
                    if r["dt_et"].date() == target_date:
                        mins = r["dt_et"].hour * 60 + r["dt_et"].minute
                        if mins <= open_min:
                            anchor_equity = r["equity"]
                        elif mins <= close_min + 5:
                            session_raw_points.append(r)

                # Downsample session into 1-minute buckets spanning the entire trading day
                minute_buckets: Dict[int, Dict[str, Any]] = {}
                minute_buckets[0] = {
                    "timestamp": f"{target_date} 09:30:00 ET",
                    "time_et": "09:30 AM",
                    "session_min": 0,
                    "minute_of_day": open_min,
                    "equity": round(anchor_equity, 2),
                    "cash": round(latest_cash, 2),
                }

                for r in session_raw_points:
                    m_of_day = r["dt_et"].hour * 60 + r["dt_et"].minute
                    s_min = max(0, min(session_total_mins, m_of_day - open_min))
                    minute_buckets[s_min] = {
                        "timestamp": r["ts"],
                        "time_et": r["dt_et"].strftime("%I:%M %p"),
                        "session_min": s_min,
                        "minute_of_day": m_of_day,
                        "equity": round(r["equity"], 2),
                        "cash": round(r["cash"], 2),
                    }

                # Ensure current real-time point is anchored
                if converted_records and converted_records[-1]["dt_et"].date() == target_date:
                    latest_r = converted_records[-1]
                    latest_m_of_day = latest_r["dt_et"].hour * 60 + latest_r["dt_et"].minute
                    latest_s_min = max(0, min(session_total_mins, latest_m_of_day - open_min))
                    minute_buckets[latest_s_min] = {
                        "timestamp": latest_r["ts"],
                        "time_et": latest_r["dt_et"].strftime("%I:%M %p"),
                        "session_min": latest_s_min,
                        "minute_of_day": latest_m_of_day,
                        "equity": round(latest_r["equity"], 2),
                        "cash": round(latest_r["cash"], 2),
                    }

                equity_history = [minute_buckets[k] for k in sorted(minute_buckets.keys())]

                # Compute session metadata
                eq_values = [p["equity"] for p in equity_history]
                start_eq = equity_history[0]["equity"] if equity_history else latest_equity
                curr_eq = equity_history[-1]["equity"] if equity_history else latest_equity
                day_high = max(eq_values) if eq_values else curr_eq
                day_low = min(eq_values) if eq_values else curr_eq
                day_pnl = round(curr_eq - start_eq, 2)
                day_pnl_pct = round((day_pnl / start_eq) * 100, 2) if start_eq > 0 else 0.0

                session_info = {
                    "target_date": target_date.strftime("%Y-%m-%d"),
                    "session_date_formatted": target_date.strftime("%A, %b %d, %Y"),
                    "open_time_et": "09:30 AM",
                    "close_time_et": f"{close_min // 60:02d}:{close_min % 60:02d} {'PM' if close_min >= 720 else 'AM'}",
                    "total_session_minutes": session_total_mins,
                    "start_equity": round(start_eq, 2),
                    "current_equity": round(curr_eq, 2),
                    "day_high": round(day_high, 2),
                    "day_low": round(day_low, 2),
                    "day_pnl": day_pnl,
                    "day_pnl_pct": day_pnl_pct,
                    "is_current_day": target_date == today_et_date,
                }

                # Rolling 24-hour history
                cutoff_24h = datetime.now(timezone.utc) - timedelta(hours=24)
                points_24h = []
                for r in all_records:
                    try:
                        dt = datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                        if dt >= cutoff_24h:
                            points_24h.append({
                                "timestamp": r["ts"],
                                "equity": round(r["equity"], 2),
                                "cash": round(r["cash"], 2),
                            })
                    except Exception:
                        pass
                if len(points_24h) > 100:
                    step = max(1, len(points_24h) // 80)
                    equity_history_24h = points_24h[::step]
                    if points_24h and (not equity_history_24h or equity_history_24h[-1] != points_24h[-1]):
                        equity_history_24h.append(points_24h[-1])
                else:
                    equity_history_24h = points_24h

            # Collect last 60 meaningful single-line log events
            for line in reversed(lines[-180:]):
                if "|" in line and not line.startswith("=") and not line.startswith("-"):
                    parts = [p.strip() for p in line.split("|", 3)]
                    if len(parts) == 4:
                        recent_logs.append(
                            {
                                "timestamp": parts[0],
                                "level": parts[1],
                                "logger": parts[2],
                                "message": parts[3],
                            }
                        )
                    if len(recent_logs) >= 45:
                        break
        except Exception as e:
            logger.warning("Error parsing log for session equity history: %s", e)

    # 4. Enrich open positions with live unrealized PnL, R-multiple, and progress gauge
    live_quotes_path = Path("logs/live_quotes.json")
    live_quotes: Dict[str, float] = {}
    if live_quotes_path.exists():
        try:
            live_quotes = json.loads(live_quotes_path.read_text(encoding="utf-8"))
        except Exception:
            live_quotes = {}

    enriched_positions: List[Dict[str, Any]] = []
    invested_value = max(0.0, latest_equity - latest_cash)

    for sym, pos in positions_map.items():
        qty = float(pos.get("quantity", 0.0))
        entry = float(pos.get("entry_price", 0.0))
        sl = float(pos.get("stop_loss", 0.0))
        init_sl = float(pos.get("initial_stop_loss", sl))
        tp = float(pos.get("take_profit", 0.0))
        side = str(pos.get("side", "LONG"))

        # Live quote if available, otherwise latest screener / highest tracked price (instrument currency)
        current_price = float(
            live_quotes.get(sym)
            or price_by_symbol.get(sym)
            or pos.get("highest_price")
            or entry
        )

        one_r = abs(entry - init_sl)
        # Money amounts in account currency, using the exchange rate recorded at entry
        # (the dashboard does not fetch live FX rates).
        fx_entry = float(pos.get("fx_rate_at_entry") or 0.0) or (1.0 if sym.endswith("_UK_EQ") else 0.0)
        if fx_entry <= 0:
            fx_entry = 1.0
        unrealized_pnl = (
            (current_price - entry) * qty if side == "LONG" else (entry - current_price) * qty
        ) * fx_entry
        pnl_pct = ((current_price - entry) / entry * 100.0) if entry > 0 else 0.0
        r_mult = ((current_price - entry) / one_r) if one_r > 0 else 0.0

        total_span = max(0.0001, tp - sl)
        gauge_pct = max(0.0, min(100.0, ((current_price - sl) / total_span) * 100.0))
        entry_marker_pct = max(0.0, min(100.0, ((entry - sl) / total_span) * 100.0))

        opened_at_str = str(pos.get("opened_at", ""))
        highest_p = max(entry, current_price, float(pos.get("highest_price") or entry))
        lowest_p = min(entry, current_price, float(pos.get("lowest_price") or entry))

        # Build trade journey trajectory from BUY anchor -> intermediate bars/ticks -> live mark
        raw_history = list(pos.get("price_history") or [])
        journey_points: List[Dict[str, Any]] = [
            {"ts": opened_at_str, "price": round(entry, 4), "event": "BUY"}
        ]

        # Backfill from 15m candles if position was opened before live price_history tracking
        if len(raw_history) <= 2 and candles_by_symbol.get(sym):
            try:
                opened_dt = datetime.fromisoformat(opened_at_str.replace("Z", "+00:00"))
                if opened_dt.tzinfo is None:
                    opened_dt = opened_dt.replace(tzinfo=timezone.utc)
                for c in candles_by_symbol.get(sym, []):
                    c_iso = str(c.get("ts_iso") or "")
                    c_dt = None
                    if c_iso:
                        try:
                            c_dt = datetime.fromisoformat(c_iso.replace("Z", "+00:00"))
                            if c_dt.tzinfo is None:
                                c_dt = c_dt.replace(tzinfo=timezone.utc)
                        except Exception:
                            c_dt = None
                    elif c.get("datetime"):
                        try:
                            parsed = datetime.strptime(
                                f"{opened_dt.year} {c['datetime']}", "%Y %b %d, %H:%M UTC"
                            ).replace(tzinfo=timezone.utc)
                            c_dt = parsed
                            c_iso = parsed.isoformat()
                        except Exception:
                            c_dt = None
                    if c_dt is not None and c_dt >= opened_dt:
                        c_price = float(c.get("c") or entry)
                        if c_price > 0:
                            journey_points.append(
                                {"ts": c_iso or str(c.get("datetime") or ""), "price": round(c_price, 4)}
                            )
            except Exception:
                pass

        for pt in raw_history:
            if not isinstance(pt, dict):
                continue
            pt_price = float(pt.get("price") or 0.0)
            pt_ts = str(pt.get("ts") or "")
            if pt_price <= 0:
                continue
            # Avoid duplicating the entry anchor
            if len(journey_points) == 1 and abs(pt_price - entry) < 1e-5 and pt_ts == opened_at_str:
                continue
            journey_points.append({"ts": pt_ts, "price": round(pt_price, 4)})

        # Always end with live mark
        now_iso = datetime.now(timezone.utc).isoformat()
        if len(journey_points) == 1 or abs(journey_points[-1]["price"] - current_price) >= 1e-4:
            journey_points.append({"ts": now_iso, "price": round(current_price, 4), "event": "NOW"})
        else:
            journey_points[-1]["event"] = "NOW"

        for jp in journey_points:
            highest_p = max(highest_p, float(jp["price"]))
            lowest_p = min(lowest_p, float(jp["price"]))

        enriched_positions.append(
            {
                "symbol": sym,
                "side": side,
                "quantity": round(qty, 4),
                "entry_price": round(entry, 4),
                "current_price": round(current_price, 4),
                "highest_price": round(highest_p, 4),
                "lowest_price": round(lowest_p, 4),
                "stop_loss": round(sl, 4),
                "initial_stop_loss": round(init_sl, 4),
                "take_profit": round(tp, 4),
                "trailing_active": bool(pos.get("trailing_active", False)),
                "tp_extensions": int(pos.get("tp_extensions", 0)),
                "unrealized_pnl": round(unrealized_pnl, 2),
                "pnl_pct": round(pnl_pct, 2),
                "r_multiple": round(r_mult, 2),
                "notional": round(qty * current_price * fx_entry, 2),
                "gauge_pct": round(gauge_pct, 1),
                "entry_marker_pct": round(entry_marker_pct, 1),
                "order_id": str(pos.get("entry_order_id", "")),
                **sleeve_info(pos.get("entry_context"), cfg),
                "exit_after": str((pos.get("entry_context") or {}).get("exit_after") or ""),
                "opened_at": opened_at_str,
                "price_history": journey_points,
            }
        )

    ai_data: Dict[str, Any] = {}
    ai_path = Path(cfg.ai_decisions_file)
    if ai_path.exists():
        try:
            ai_data = json.loads(ai_path.read_text(encoding="utf-8"))
        except Exception:
            ai_data = {}

    ai_engine = (
        f"Google Gemini ({cfg.gemini_model})"
        if (cfg.gemini_api_key and "your_" not in cfg.gemini_api_key.lower())
        else "Quant News & Catalyst Engine (Set GEMINI_API_KEY for LLM)"
    )

    now_utc = datetime.now(timezone.utc)
    ttl_sec = max(60, int(cfg.ai_decision_ttl_minutes) * 60)
    raw_decisions: List[Dict[str, Any]] = list(ai_data.get("decisions") or [])
    active_decisions: List[Dict[str, Any]] = []
    expired_decisions: List[Dict[str, Any]] = []

    for d in raw_decisions:
        if not isinstance(d, dict):
            continue
        item = dict(d)
        sym = str(item.get("symbol") or "")
        is_held = sym in positions_map and item.get("decision") in {"APPROVE", "ROTATE"}
        item["is_held"] = is_held

        age_sec = 0.0
        ts_str = str(item.get("timestamp") or "")
        if ts_str:
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_sec = max(0.0, (now_utc - dt).total_seconds())
            except Exception:
                age_sec = 0.0

        is_expired = (not is_held) and (age_sec > ttl_sec)
        item["is_expired"] = is_expired
        if is_expired:
            expired_decisions.append(item)
        else:
            active_decisions.append(item)

    # 5. Load live runtime state (`logs/bot_runtime.json`), cooldowns, closed trades, and 4-gate diagnostics
    runtime_data: Dict[str, Any] = {}
    runtime_path = Path("logs/bot_runtime.json")
    if runtime_path.exists():
        try:
            runtime_data = json.loads(runtime_path.read_text(encoding="utf-8"))
        except Exception:
            runtime_data = {}

    # Compute US Market Session status (America/New_York)
    us_session_state = "OPEN"
    us_session_badge = "GREEN"
    us_session_detail = "Regular US Session (09:30–16:00 ET)"
    seconds_to_market_open = 0
    seconds_to_market_close = 0
    total_closed_seconds = 63000
    market_is_open = False
    next_open_str = ""
    next_open_iso = ""
    try:
        now_et = now_utc.astimezone(ZoneInfo("America/New_York"))
        et_str = now_et.strftime("%H:%M ET")
        mins_et = now_et.hour * 60 + now_et.minute
        open_min = 9 * 60 + 30
        close_min = market_close_minute(now_et.date())
        today_is_trading = is_trading_day(now_et.date())

        if today_is_trading and mins_et < open_min:
            next_open_date = now_et.date()
        else:
            next_open_date = next_trading_day(now_et.date())

        next_open_dt = datetime(
            next_open_date.year,
            next_open_date.month,
            next_open_date.day,
            9,
            30,
            tzinfo=ZoneInfo("America/New_York"),
        )
        next_open_iso = next_open_dt.isoformat()
        next_open_str = next_open_date.strftime("%a %d %b") + " 09:30 ET (14:30 UK)"

        if not today_is_trading:
            label = holiday_name(now_et.date()) or "Weekend"
            us_session_state = "WEEKEND (CLOSED)" if label == "Weekend" else "HOLIDAY (CLOSED)"
            us_session_badge = "AMBER"
            us_session_detail = f"{label} ({et_str}) • Reopens {next_open_str}"
            seconds_to_market_open = max(0, int((next_open_dt - now_et).total_seconds()))
        elif mins_et < open_min:
            wait_m = open_min - mins_et
            us_session_state = "PRE-MARKET"
            us_session_badge = "AMBER"
            us_session_detail = f"Pre-Market ({et_str}) • Regular session opens in {wait_m // 60}h {wait_m % 60}m (14:30 UK)"
            seconds_to_market_open = max(0, int((next_open_dt - now_et).total_seconds()))
        elif mins_et >= close_min:
            us_session_state = "AFTER-HOURS"
            us_session_badge = "AMBER"
            us_session_detail = f"US Market Closed ({et_str}) • Next regular session {next_open_str}"
            seconds_to_market_open = max(0, int((next_open_dt - now_et).total_seconds()))
        elif mins_et < open_min + cfg.skip_opening_minutes:
            rem_m = (open_min + cfg.skip_opening_minutes) - mins_et
            us_session_state = "OPENING GUARD"
            us_session_badge = "AMBER"
            us_session_detail = f"Opening-Bell Whipsaw Guard ({et_str}) • Entries unlock in {rem_m}m"
            market_is_open = True
            close_dt = datetime(
                now_et.year,
                now_et.month,
                now_et.day,
                close_min // 60,
                close_min % 60,
                tzinfo=ZoneInfo("America/New_York"),
            )
            seconds_to_market_close = max(0, int((close_dt - now_et).total_seconds()))
        else:
            rem_m = close_min - mins_et
            early = " • EARLY CLOSE 13:00 ET" if is_early_close(now_et.date()) else ""
            us_session_state = "MARKET OPEN"
            us_session_badge = "GREEN"
            us_session_detail = f"Regular Session ({et_str}) • Closes in {rem_m // 60}h {rem_m % 60}m{early}"
            market_is_open = True
            close_dt = datetime(
                now_et.year,
                now_et.month,
                now_et.day,
                close_min // 60,
                close_min % 60,
                tzinfo=ZoneInfo("America/New_York"),
            )
            seconds_to_market_close = max(0, int((close_dt - now_et).total_seconds()))

        total_closed_seconds = 63000
        if not today_is_trading or now_et.weekday() >= 4:
            total_closed_seconds = int(65.5 * 3600)
        elif (next_open_dt - now_et).total_seconds() > 86400:
            total_closed_seconds = max(63000, int((next_open_dt - now_et).total_seconds()) + 3600)
    except Exception:
        pass

    # Compute UK Market Session status (Europe/London: 08:00-16:30 London time, Mon-Fri)
    uk_session_state = "CLOSED"
    uk_session_badge = "AMBER"
    uk_session_detail = "London Stock Exchange (08:00–16:30 UK)"
    seconds_to_uk_open = 0
    seconds_to_uk_close = 0
    total_uk_closed_seconds = 55800  # 15.5 hours weekday night (16:30 to 08:00)
    uk_market_is_open = False
    next_uk_open_str = ""
    next_uk_open_iso = ""

    try:
        now_uk = now_utc.astimezone(ZoneInfo("Europe/London"))
        uk_str = now_uk.strftime("%H:%M UK")
        mins_uk = now_uk.hour * 60 + now_uk.minute
        uk_open_min = 8 * 60  # 08:00
        uk_close_min = 16 * 60 + 30  # 16:30
        is_uk_weekday = now_uk.weekday() < 5

        if is_uk_weekday and mins_uk < uk_open_min:
            next_uk_open_date = now_uk.date()
        elif is_uk_weekday and mins_uk < uk_close_min:
            next_uk_open_date = now_uk.date()
        else:
            days_ahead = (7 - now_uk.weekday()) if now_uk.weekday() >= 4 else 1
            next_uk_open_date = now_uk.date() + timedelta(days=days_ahead)

        next_uk_open_dt = datetime(
            next_uk_open_date.year,
            next_uk_open_date.month,
            next_uk_open_date.day,
            8,
            0,
            tzinfo=ZoneInfo("Europe/London"),
        )
        next_uk_open_iso = next_uk_open_dt.isoformat()
        next_uk_open_str = next_uk_open_date.strftime("%a %d %b") + " 08:00 UK"

        if not is_uk_weekday:
            uk_session_state = "WEEKEND (CLOSED)"
            uk_session_badge = "AMBER"
            uk_session_detail = f"Weekend ({uk_str}) • Reopens {next_uk_open_str}"
            seconds_to_uk_open = max(0, int((next_uk_open_dt - now_uk).total_seconds()))
            total_uk_closed_seconds = int(63.5 * 3600)
        elif mins_uk < uk_open_min:
            wait_m = uk_open_min - mins_uk
            uk_session_state = "PRE-MARKET"
            uk_session_badge = "AMBER"
            uk_session_detail = f"London Pre-Market ({uk_str}) • LSE opens in {wait_m // 60}h {wait_m % 60}m"
            seconds_to_uk_open = max(0, int((next_uk_open_dt - now_uk).total_seconds()))
            total_uk_closed_seconds = 55800
        elif mins_uk >= uk_close_min:
            uk_session_state = "MARKET CLOSED"
            uk_session_badge = "AMBER"
            uk_session_detail = f"LSE Closed ({uk_str}) • Reopens {next_uk_open_str}"
            seconds_to_uk_open = max(0, int((next_uk_open_dt - now_uk).total_seconds()))
            total_uk_closed_seconds = 55800 if now_uk.weekday() < 4 else int(63.5 * 3600)
        elif mins_uk < uk_open_min + cfg.skip_opening_minutes:
            rem_m = (uk_open_min + cfg.skip_opening_minutes) - mins_uk
            uk_session_state = "OPENING GUARD"
            uk_session_badge = "AMBER"
            uk_session_detail = f"LSE Opening Guard ({uk_str}) • Entries unlock in {rem_m}m"
            uk_market_is_open = True
            close_uk_dt = datetime(
                now_uk.year,
                now_uk.month,
                now_uk.day,
                16,
                30,
                tzinfo=ZoneInfo("Europe/London"),
            )
            seconds_to_uk_close = max(0, int((close_uk_dt - now_uk).total_seconds()))
        else:
            rem_m = uk_close_min - mins_uk
            uk_session_state = "MARKET OPEN"
            uk_session_badge = "GREEN"
            uk_session_detail = f"LSE 3x ETP Session ({uk_str}) • Closes in {rem_m // 60}h {rem_m % 60}m"
            uk_market_is_open = True
            close_uk_dt = datetime(
                now_uk.year,
                now_uk.month,
                now_uk.day,
                16,
                30,
                tzinfo=ZoneInfo("Europe/London"),
            )
            seconds_to_uk_close = max(0, int((close_uk_dt - now_uk).total_seconds()))
    except Exception:
        pass

    # Compute 15m candle scan countdown & 15s poll progress
    tf_seconds = 900 if cfg.timeframe.lower() == "15m" else 900
    epoch_sec = int(now_utc.timestamp())
    elapsed_in_bar = epoch_sec % tf_seconds
    seconds_to_next_scan = tf_seconds - elapsed_in_bar
    scan_progress_pct = round((elapsed_in_bar / tf_seconds) * 100.0, 1)

    # Active post-loss cooldowns
    raw_cooldowns: Dict[str, Any] = state_data.get("cooldown_until", {})
    active_cooldowns: List[Dict[str, Any]] = []
    cooldown_set = set()
    if isinstance(raw_cooldowns, dict):
        for sym, exp_iso in raw_cooldowns.items():
            try:
                exp_dt = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                rem_sec = int((exp_dt - now_utc).total_seconds())
                if rem_sec > 0:
                    cooldown_set.add(sym)
                    active_cooldowns.append(
                        {
                            "symbol": sym,
                            "remaining_minutes": max(1, rem_sec // 60),
                            "until_utc": exp_dt.strftime("%H:%M UTC"),
                        }
                    )
            except Exception:
                pass

    # Broad market regime & effective minimum score
    regime_state = str(runtime_data.get("market_regime") or "BULLISH")
    regime_summary = str(
        runtime_data.get("market_regime_summary")
        or f"Benchmark {cfg.market_benchmark_symbol} (Min Score Required: {cfg.min_recommendation_score:.0f})"
    )
    effective_min_score = float(
        runtime_data.get("effective_min_score") or cfg.min_recommendation_score
    )

    # Build "Closest Candidate (Gate 4)" and "Warming-Up Watch Radar"
    unheld_recs = [
        r for r in recommendations if str(r.get("symbol")) not in positions_map
    ]
    gate4_status = "WAITING FOR SCAN"
    gate4_badge = "AMBER"
    gate4_detail = "Waiting for the screener scan..."
    watch_radar: List[Dict[str, Any]] = []

    if unheld_recs:
        top_u = unheld_recs[0]
        t_sym = str(top_u.get("symbol", ""))
        t_score = float(top_u.get("score", 0.0))
        t_rating = str(top_u.get("rating", "HOLD"))
        t_thesis = str(top_u.get("thesis", ""))
        t_rvol = float(top_u.get("rvol", 0.0))
        t_act = bool(top_u.get("actionable", False))

        if t_sym in cooldown_set:
            gate4_status = f"{t_sym} IN COOLDOWN"
            gate4_badge = "AMBER"
            gate4_detail = f"#1 {t_sym} scored {t_score:.1f}/100, but is in its {cfg.cooldown_minutes_after_loss}-minute post-loss cooldown."
        elif t_act and t_score >= effective_min_score:
            gate4_status = f"{t_sym} ACTIONABLE ({t_score:.1f})"
            gate4_badge = "GREEN"
            gate4_detail = f"#1 {t_sym} ({t_rating}, {t_score:.1f}/100, RVOL {t_rvol:.2f}x) meets all sniper criteria!"
        elif "Overextended" in t_thesis:
            gate4_status = f"{t_sym} OVEREXTENDED"
            gate4_badge = "AMBER"
            gate4_detail = f"#1 {t_sym} ({t_score:.1f}/100) stretched too far above EMA20 — waiting for pullback."
        elif t_rvol < cfg.min_rvol_for_entry:
            gate4_status = f"{t_sym} LOW VOLUME"
            gate4_badge = "AMBER"
            gate4_detail = f"#1 {t_sym} ({t_score:.1f}/100) has RVOL {t_rvol:.2f}x (needs >= {cfg.min_rvol_for_entry:.2f}x)."
        else:
            gap = max(0.0, effective_min_score - t_score)
            gate4_status = f"{t_sym} ({t_score:.1f} / {effective_min_score:.0f})"
            gate4_badge = "AMBER"
            gate4_detail = f"Closest is {t_sym} at {t_score:.1f}/100 ({gap:.1f} pts shy of {effective_min_score:.0f} sniper threshold)."

        for r in unheld_recs[:6]:
            r_sym = str(r.get("symbol", ""))
            r_score = float(r.get("score", 0.0))
            r_rvol = float(r.get("rvol", 0.0))
            r_rsi = float(r.get("rsi", 50.0))
            r_thesis = str(r.get("thesis", ""))
            if r_sym in cooldown_set:
                blocker = f"In {cfg.cooldown_minutes_after_loss}-minute post-loss cooldown"
            elif "Overextended" in r_thesis:
                blocker = f"Wait for pullback toward EMA20 (${float(r.get('ema_fast', 0.0)):.2f})"
            elif r_rvol < cfg.min_rvol_for_entry:
                blocker = f"Needs volume surge (RVOL {r_rvol:.2f}x -> {cfg.min_rvol_for_entry:.1f}x)"
            elif r_score < effective_min_score:
                blocker = f"Needs +{(effective_min_score - r_score):.1f} score pts (RSI {r_rsi:.1f})"
            else:
                blocker = "Ready for next candle evaluation"
            watch_radar.append(
                {
                    "symbol": r_sym,
                    "score": round(r_score, 1),
                    "rating": str(r.get("rating", "HOLD")),
                    "price": round(float(r.get("close_price", 0.0)), 2),
                    "rvol": round(r_rvol, 2),
                    "blocker": blocker,
                }
            )

    open_cnt = len(enriched_positions)
    max_cnt = cfg.total_position_capacity
    # Intraday trades, gap-rebound trades and each swing sleeve have separate slot pools
    intraday = [p for p in enriched_positions if not p.get("sleeve")]
    gap_cnt = sum(1 for p in enriched_positions if p.get("strategy") == "gap_rebound")
    intra_cnt = len(intraday)
    us_cnt = sum(1 for p in intraday if not str(p.get("symbol", "")).endswith("_UK_EQ"))
    uk_cnt = sum(1 for p in intraday if str(p.get("symbol", "")).endswith("_UK_EQ"))
    max_us = cfg.max_us_positions
    max_uk = cfg.max_uk_positions
    slots_free = max(0, cfg.max_open_positions - intra_cnt)
    ccy_sym = {"GBP": "£", "USD": "$", "EUR": "€"}.get(cfg.account_currency, "")
    uk_part = f" • 🇬🇧 {uk_cnt}/{max_uk} UK ETP" if cfg.enable_uk_etp_sleeve else ""
    gap_part = f" • {gap_cnt}/{cfg.gap_rebound_max_positions} gap-rebound" if cfg.enable_gap_rebound else ""
    for sleeve in cfg.enabled_swing_sleeves:
        held = sum(1 for p in enriched_positions if p.get("strategy") == sleeve)
        gap_part += f" • {held}/{cfg.swing_slots} {_swing_label(sleeve).lower()}"
    rotation_part = "AI rotation active (>=80 score)" if (cfg.enable_ai_manager and cfg.ai_slot_rotation_enabled) else "no slot rotation"
    gate2_status = (
        f"Intraday {intra_cnt}/{cfg.max_open_positions} ({slots_free} OPEN)"
        if slots_free > 0
        else f"{cfg.max_open_positions}/{cfg.max_open_positions} INTRADAY SLOTS FULL"
    )
    gate2_badge = "GREEN" if slots_free > 0 else "AMBER"
    gate2_detail = (
        f"{intra_cnt}/{cfg.max_open_positions} intraday (🇺🇸 {us_cnt}/{max_us} US{uk_part}){gap_part} • {ccy_sym}{latest_cash:.2f} free cash ready"
        if slots_free > 0
        else f"All {cfg.max_open_positions} intraday slots full (🇺🇸 {us_cnt}/{max_us} US{uk_part}){gap_part} • {rotation_part}"
    )

    if not cfg.enable_intraday_entries:
        gate2_status, gate2_badge = "INTRADAY ENTRIES OFF", "AMBER"
        gate2_detail = (
            f"The intraday strategy is switched off and opens nothing new ({intra_cnt} still held)"
            f"{gap_part} • {ccy_sym}{latest_cash:.2f} free cash"
        )

    gate3_badge = "GREEN" if regime_state == "BULLISH" else ("AMBER" if regime_state == "CAUTIOUS" else "RED")
    gates = [
        {
            "title": "Gate 1 • US Market Session",
            "status": us_session_state,
            "badge": us_session_badge,
            "detail": us_session_detail,
        },
        {
            "title": "Gate 2 • Portfolio Capacity",
            "status": gate2_status,
            "badge": gate2_badge,
            "detail": gate2_detail,
        },
        {
            "title": f"Gate 3 • Market Regime ({cfg.market_benchmark_symbol})",
            "status": f"{regime_state} (Min {effective_min_score:.0f})",
            "badge": gate3_badge,
            "detail": regime_summary,
        },
        {
            "title": "Gate 4 • Closest Candidate",
            "status": gate4_status,
            "badge": gate4_badge,
            "detail": gate4_detail,
        },
    ]
    top_pick = (
        f"{unheld_recs[0].get('symbol', '')} ({float(unheld_recs[0].get('score', 0.0)):.0f}/100)" if unheld_recs else None
    )
    gates = idle_intraday_gates(cfg, gates, top_pick)

    closed_trades_list: List[Dict[str, Any]] = [
        dict(t) for t in list(state_data.get("closed_trades") or [])[:25] if isinstance(t, dict)
    ]
    postmortems_list: List[Dict[str, Any]] = []
    try:
        pm_path = Path(cfg.ai_decisions_file).parent / "loss_postmortems.json"
        if pm_path.exists():
            pm_raw = json.loads(pm_path.read_text(encoding="utf-8"))
            if isinstance(pm_raw, dict):
                postmortems_list = [x for x in pm_raw.get("postmortems", []) if isinstance(x, dict)]
    except Exception:
        postmortems_list = []

    pm_by_key = {
        (str(x.get("symbol", "")), str(x.get("closed_at", ""))[:16]): x
        for x in postmortems_list
    }
    try:
        from bot.ai_manager import AIPortfolioManager

        pm_helper = AIPortfolioManager(cfg)
    except Exception:
        pm_helper = None

    for t in closed_trades_list:
        if float(t.get("net_pnl") or 0.0) < 0.0:
            k = (str(t.get("symbol", "")), str(t.get("closed_at", ""))[:16])
            pm_obj = pm_by_key.get(k)
            if pm_obj is None and pm_helper is not None:
                pm_obj = pm_helper._build_deterministic_postmortem(t)
            if pm_obj is not None:
                t["postmortem"] = pm_obj
                t["outcome_tag"] = pm_obj.get("outcome_tag", t.get("outcome_tag", "STOPPED_OUT"))

    return {
        "version": __version__,
        "server_time_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "last_heartbeat": last_heartbeat_ts,
        "execution_mode": bot_mode,
        "endpoint": cfg.resolved_t212_base_url if cfg.execution_mode in {"demo", "live"} else "Local Paper Sim",
        "timeframe": cfg.timeframe,
        "stop_loss_atr_mult": cfg.stop_loss_atr_mult,
        "take_profit_atr_mult": cfg.take_profit_atr_mult,
        "rules": build_rules(cfg, recommendations),
        "activity": {
            "state": str(runtime_data.get("state") or "MONITORING"),
            "detail": str(
                runtime_data.get("detail")
                or f"Monitoring {open_cnt}/{max_cnt} positions every {cfg.poll_interval_sec}s; scanning {len(recommendations)} stocks every {cfg.timeframe} candle."
            ),
            "updated_at": str(runtime_data.get("updated_at") or ""),
            "seconds_to_next_scan": seconds_to_next_scan,
            "scan_progress_pct": scan_progress_pct,
            "poll_interval_sec": cfg.poll_interval_sec,
        },
        "market_session": {
            "state": us_session_state,
            "badge": us_session_badge,
            "detail": us_session_detail,
            "is_open": market_is_open,
            "seconds_to_open": seconds_to_market_open,
            "seconds_to_close": seconds_to_market_close,
            "total_closed_seconds": total_closed_seconds,
            "next_open_str": next_open_str,
            "next_open_iso": next_open_iso,
        },
        "uk_market_session": {
            "state": uk_session_state,
            "badge": uk_session_badge,
            "detail": uk_session_detail,
            "is_open": uk_market_is_open,
            "seconds_to_open": seconds_to_uk_open,
            "seconds_to_close": seconds_to_uk_close,
            "total_closed_seconds": total_uk_closed_seconds,
            "next_open_str": next_uk_open_str,
            "next_open_iso": next_uk_open_iso,
        },
        "gates": gates,
        "cooldowns": active_cooldowns,
        "watch_radar": watch_radar[:4],
        "closed_trades": closed_trades_list,
        "account_currency": cfg.account_currency,
        "long_term": build_long_term_performance(state_path.parent),
        "account_currency_symbol": {"GBP": "£", "USD": "$", "EUR": "€"}.get(cfg.account_currency, ""),
        "equity_history": locals().get("equity_history", []),
        "equity_history_24h": locals().get("equity_history_24h", []),
        "session_info": locals().get("session_info", {}),
        "portfolio": {
            "total_equity": round(latest_equity, 2),
            "free_cash": round(latest_cash, 2),
            "invested_value": round(max(0.0, latest_equity - latest_cash), 2),
            "realized_pnl": round(realized_pnl, 2),
            "realized_pnl_today": round(realized_pnl_today, 2),
            "open_positions_count": len(enriched_positions),
            "max_open_positions": cfg.total_position_capacity,
            "drawdown_24h_pct": round(latest_dd_pct, 2),
            "max_drawdown_24h_pct": round(cfg.max_daily_drawdown_pct * 100.0, 2),
            "circuit_breaker_tripped": latest_dd_pct >= (cfg.max_daily_drawdown_pct * 100.0),
        },
        "positions": enriched_positions,
        "ai_manager": {
            "enabled": cfg.enable_ai_manager,
            "engine": ai_data.get("engine") or ai_engine,
            "ttl_minutes": cfg.ai_decision_ttl_minutes,
            "last_scan_status": str(ai_data.get("last_scan_status") or ""),
            "last_scan_timestamp": str(ai_data.get("last_scan_timestamp") or ""),
            "decisions": active_decisions[:6],
            "expired_decisions": expired_decisions[:8],
        },
        "screener": {
            "generated_at": rec_data.get("generated_at", ""),
            "count": len(recommendations),
            "top_pick": rec_data.get("top_pick", ""),
            "recommendations": recommendations,
        },
        "logs": recent_logs,
    }


WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_DIR = WEB_DIR / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
TEMPLATES_DIR = WEB_DIR / "templates"


def _load_dashboard_html() -> str:
    html_file = TEMPLATES_DIR / "index.html"
    if html_file.exists():
        return html_file.read_text(encoding="utf-8")
    return "<!DOCTYPE html><html><body><h1>Trading Bot Dashboard</h1><p>Template not found.</p></body></html>"


DASHBOARD_HTML: str = _load_dashboard_html()


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """Lightweight HTTP handler serving the HTML UI, static assets, and `/api/status` JSON feed."""

    config: Optional[Config] = None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/mobile/chart":
            query = parse_qs(parsed.query)
            symbol = (query.get("symbol") or [""])[0]
            try:
                bars = int((query.get("bars") or ["130"])[0])
                status, payload = 200, build_mobile_chart(self.config, symbol, bars)
            except ChartSymbolNotAllowed:
                status, payload = 404, {"error": f"{symbol} is not in the bot's universe"}
            except Exception as exc:
                logger.warning("Mobile chart for %s failed: %s", symbol, exc)
                status, payload = 502, {"error": "Price data unavailable right now"}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/mobile":
            body = json.dumps(build_mobile_snapshot(self.config)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/m", "/m/"):
            # Phone-friendly read-only page; independent of the main dashboard files
            body = (TEMPLATES_DIR / "mobile.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/status"):
            payload = build_dashboard_snapshot(self.config)
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/static/"):
            rel_path = path[len("/static/") :].lstrip("/")
            file_path = (STATIC_DIR / rel_path).resolve()
            if file_path.is_file() and file_path.is_relative_to(STATIC_DIR.resolve()):
                mime_type, _ = mimetypes.guess_type(str(file_path))
                if not mime_type:
                    mime_type = "application/octet-stream"
                body = file_path.read_bytes()
                self.send_response(200)
                content_type = (
                    f"{mime_type}; charset=utf-8"
                    if "text" in mime_type or "javascript" in mime_type
                    else mime_type
                )
                self.send_header("Content-Type", content_type)
                # Revalidate every load so browsers pick up dashboard updates straight after a deploy
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            else:
                self.send_error(404, "Static file not found")
                return

        html_file = TEMPLATES_DIR / "index.html"
        if html_file.exists():
            body = html_file.read_bytes()
        else:
            body = DASHBOARD_HTML.encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy HTTP access logs per poll
        return


def start_background_dashboard(
    config: Config, host: str = "0.0.0.0", port: int = 8050
) -> Optional[ThreadingHTTPServer]:
    """Start the dashboard server on a background daemon thread if the port is free."""
    probe_host = "127.0.0.1" if host in {"0.0.0.0", ""} else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sock.connect_ex((probe_host, port)) == 0:
            logger.info("Web Dashboard already running on port %d", port)
            return None

    DashboardRequestHandler.config = config
    server = ThreadingHTTPServer((host, port), DashboardRequestHandler)
    thread = threading.Thread(
        target=server.serve_forever, name="t212-dashboard", daemon=True
    )
    thread.start()
    logger.info("Live Web GUI Dashboard started at http://%s:%d", host, port)
    return server


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Trading 212 Bot Live Web GUI Dashboard"
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8050, help="Port number (default: 8050)")
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Automatically open the dashboard in your default web browser",
    )
    args = parser.parse_args()

    cfg = Config.from_env()
    DashboardRequestHandler.config = cfg
    server = ThreadingHTTPServer((args.host, args.port), DashboardRequestHandler)
    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    url = f"http://{display_host}:{args.port}"
    print(f"Trading 212 Live Web Dashboard running at: {url} (bound to {args.host}:{args.port})")
    print("Press Ctrl+C to stop the dashboard server.")

    if args.open_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard server...")
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

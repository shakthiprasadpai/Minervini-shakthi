"""MCP server for the 5paisa Trade Desk.

Lets Claude (Claude Desktop / Claude Code) read and update the dashboard's picks
and size positions. It shares picks.json with the dashboard through picks_store,
so the Screener page shows every change on its next refresh.

Deliberately NO order tools: orders are placed only from the dashboard, where the
typed-symbol confirmation, risk limits and stop-loss watcher live.

Run (stdio):  python mcp_server.py
"""
import json
import os
import urllib.request

from mcp.server.fastmcp import FastMCP

import picks_store as ps

mcp = FastMCP("fivepaisa-desk")
DASH = os.getenv("DASHBOARD_URL", "http://127.0.0.1:5000")


def _wrap(fn, *a, **k):
    try:
        return fn(*a, **k)
    except ps.PicksError as e:
        return {"error": str(e)}


@mcp.tool()
def dashboard_status() -> dict:
    """Is the Trade Desk running, which mode (MOCK / DRY-RUN / LIVE) and is a broker session logged in?"""
    try:
        with urllib.request.urlopen(DASH + "/api/health", timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": "Dashboard not reachable at %s (%s). Start start_live.bat." % (DASH, e)}


@mcp.tool()
def list_picks() -> dict:
    """All screener picks with data date, levels for both plans, and risk:reward."""
    d = ps.load()
    out = []
    for p in d["picks"]:
        risk = p["entry"] - p["stop"]
        out.append({k: p.get(k) for k in ("symbol", "segment", "close", "hi52", "sma50", "sma150", "sma200", "entry", "stop", "t1", "t2", "plans", "rs_rating")}
                   | {"rr_t1": round((p["t1"] - p["entry"]) / risk, 2)})
    return {"asof": d.get("asof"), "picks": out}


@mcp.tool()
def update_market_data(symbol: str, asof: str, close: float, hi52: float = None, lo52: float = None,
                       sma50: float = None, sma150: float = None, sma200: float = None,
                       sma200_prev: float = None) -> dict:
    """Refresh a pick's close, 52-week range and moving averages (use sma200_prev = the 200DMA about 22 sessions ago). asof e.g. '2026-11-13'."""
    return _wrap(ps.update_market_data, symbol, asof, close=close, hi52=hi52, lo52=lo52, sma50=sma50,
                 sma150=sma150, sma200=sma200, sma200_prev=sma200_prev)


@mcp.tool()
def set_plan(symbol: str, plan: str, entry: float, stop: float, t1: float, t2: float,
             order_type: str = None, asof: str = None) -> dict:
    """Set the 'breakout' or 'pullback' plan for a pick. Needs stop < entry < t1 <= t2. Breakout also becomes the default entry/stop. These are proposals; you still place orders in the dashboard."""
    return _wrap(ps.set_plan, symbol, plan, entry, stop, t1, t2, order_type=order_type, asof=asof)


@mcp.tool()
def set_rs_rating(symbol: str, rating: int, asof: str, p3: float = None, p6: float = None, p12: float = None,
                  source: str = "") -> dict:
    """Save a pick's RS rating (1-99 percentile of price return vs the whole market). p3/p6/p12 = the 3m/6m/12m return percentiles it came from. Shown on the Overview page as rule 8 (70+ passes)."""
    return _wrap(ps.set_rs_rating, symbol, rating, asof, p3=p3, p6=p6, p12=p12, source=source)


@mcp.tool()
def add_pick(symbol: str, name: str, cap: str, close: float, hi52: float, lo52: float, atr: float, sma50: float,
             sma200: float, sma150: float = None, sma200_prev: float = None, mode: str = "Swing", segment: str = "",
             scrip_code: int = None, pattern: str = "", note: str = "", ipo: bool = False, asof: str = None) -> dict:
    """Add or replace a pick (cap = Large/Mid/Small/Micro/Nano). Breakout and pullback plans are built from the 14-day ATR; the Screener shows it on the next refresh."""
    return _wrap(ps.add_pick, symbol, name, cap, close, hi52, lo52, atr, sma50, sma200, sma150=sma150,
                 sma200_prev=sma200_prev, mode=mode, segment=segment, scrip_code=scrip_code, pattern=pattern,
                 note=note, ipo=ipo, asof=asof)


@mcp.tool()
def set_rs_from_counts(symbol: str, above3: int, above6: int, above12: int, total: int, asof: str, source: str = "") -> dict:
    """Set the RS rating from rank counts: above3/6/12 = number of listed stocks with a higher 3m/6m/12m return, total = stocks ranked (e.g. from a screener's counts). Computes the 40/30/30 percentile rating itself."""
    return _wrap(ps.set_rs_from_counts, symbol, above3, above6, above12, total, asof, source=source)


@mcp.tool()
def queue_stock(symbol: str, cap: str = None, mode: str = "Swing", name: str = None, ipo: bool = False, scrip_code: int = None) -> dict:
    """Queue a stock for automatic checking. The running dashboard fetches its candles, tests the Minervini trend template and adds it to the picks with entry/stop/targets only if all 7 rules pass; otherwise it is listed under rejected with the reasons. cap = Large/Mid/Small/Micro/Nano."""
    return _wrap(ps.queue_stock, symbol, cap=cap, mode=mode, name=name, ipo=ipo, scrip_code=scrip_code)


@mcp.tool()
def size_position(capital: float, risk_pct: float, entry: float, stop: float) -> dict:
    """Shares to buy so that a stop-out loses risk_pct % of capital (same rule as the dashboard ticket)."""
    return _wrap(ps.size_position, capital, risk_pct, entry, stop)


if __name__ == "__main__":
    mcp.run()

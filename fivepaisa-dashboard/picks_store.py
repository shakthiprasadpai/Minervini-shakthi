"""Single place that reads and writes picks.json.

Used by the dashboard (app.py) and the MCP server (mcp_server.py) so both see
the same data. Writes are atomic and keep a .bak copy of the previous file.
"""
import json
import os
import re
import tempfile
import threading
from pathlib import Path

import plan_levels

PATH = Path(__file__).with_name("picks.json")
_LOCK = threading.RLock()

DATA_FIELDS = ("close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev")
ORDER_TYPES = ("STOP_ENTRY", "LIMIT", "MARKET")


class PicksError(Exception):
    pass


def load():
    with _LOCK:
        return json.loads(PATH.read_text(encoding="utf-8"))


def _save(data):
    with _LOCK:
        if PATH.exists():
            PATH.with_suffix(".json.bak").write_text(PATH.read_text(encoding="utf-8"), encoding="utf-8")
        fd, tmp = tempfile.mkstemp(dir=str(PATH.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, PATH)


def _find(data, symbol):
    sym = str(symbol).strip().upper()
    for p in data["picks"]:
        if p["symbol"].upper() == sym:
            return p
    raise PicksError("No pick named %s" % sym)


def _num(v, name):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise PicksError("%s must be a number" % name)
    if x <= 0:
        raise PicksError("%s must be positive" % name)
    return round(x, 2)


def validate_levels(entry, stop, t1, t2):
    if not (stop < entry < t1 <= t2):
        raise PicksError("Levels must satisfy stop < entry < t1 <= t2 (long trades only)")


def update_market_data(symbol, asof=None, **fields):
    """Update close / 52w / moving averages for one pick."""
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        for k, v in fields.items():
            if v is None:
                continue
            if k not in DATA_FIELDS:
                raise PicksError("Unknown field %s (allowed: %s)" % (k, ", ".join(DATA_FIELDS)))
            p[k] = _num(v, k)
        if asof:
            data["asof"] = data["checks_asof"] = str(asof)
        _save(data)
        return p


def set_plan(symbol, plan, entry, stop, t1, t2, order_type=None, label=None, asof=None):
    """Set the breakout or pullback plan. The breakout plan is also the top-level entry/stop."""
    plan = str(plan).lower()
    if plan not in ("breakout", "pullback"):
        raise PicksError("plan must be breakout or pullback")
    entry, stop, t1, t2 = (_num(x, n) for x, n in ((entry, "entry"), (stop, "stop"), (t1, "t1"), (t2, "t2")))
    validate_levels(entry, stop, t1, t2)
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        plans = p.setdefault("plans", {})
        cur = plans.get(plan, {})
        ot = order_type or cur.get("order_type") or ("STOP_ENTRY" if plan == "breakout" else "LIMIT")
        if ot not in ORDER_TYPES:
            raise PicksError("order_type must be one of %s" % ", ".join(ORDER_TYPES))
        plans[plan] = {"label": label or cur.get("label") or plan.title(), "entry": entry, "stop": stop,
                       "t1": t1, "t2": t2, "order_type": ot}
        if plan == "breakout":
            p.update(entry=entry, stop=stop, t1=t1, t2=t2, order_type=ot)
        if asof:
            data["asof"] = data["checks_asof"] = str(asof)
        _save(data)
        return p


def set_rs_rating(symbol, rating, asof, p3=None, p6=None, p12=None, source=""):
    """Save an approximate IBD-style RS rating (1-99 percentile of price return vs the whole market) for one pick.
    p3/p6/p12 are the 3m/6m/12m return percentiles it was built from (optional, for reference)."""
    try:
        rating = int(round(float(rating)))
    except (TypeError, ValueError):
        raise PicksError("rating must be a number from 1 to 99")
    if not 1 <= rating <= 99:
        raise PicksError("rating must be from 1 to 99")
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        rs = {"value": rating, "asof": str(asof), "source": str(source or "")}
        for k, v in (("p3", p3), ("p6", p6), ("p12", p12)):
            if v is not None:
                rs[k] = round(float(v), 1)
        p["rs_rating"] = rs
        _save(data)
        return p


CAPS = ("Large", "Mid", "Small", "Micro", "Nano")


def add_pick(symbol, name, cap, close, hi52, lo52, atr, sma50, sma200, sma150=None, sma200_prev=None,
             mode="Swing", segment="", scrip_code=None, pattern="", note="", ipo=False, asof=None):
    """Add (or replace) a pick and build its breakout and pullback plans from ATR. Long only."""
    sym = str(symbol).strip().upper()
    if not sym or len(sym) > 20:
        raise PicksError("symbol is required")
    if cap not in CAPS:
        raise PicksError("cap must be one of %s" % ", ".join(CAPS))
    if mode not in ("Swing", "Intraday"):
        raise PicksError("mode must be Swing or Intraday")
    nums = {k: _num(v, k) for k, v in (("close", close), ("hi52", hi52), ("lo52", lo52), ("atr", atr))}
    for k, v in (("sma50", sma50), ("sma200", sma200), ("sma150", sma150), ("sma200_prev", sma200_prev)):
        if v is not None:   # a recent listing has no 150/200-day average yet
            nums[k] = _num(v, k)
    try:
        atr_v = nums.pop("atr")
        plans = plan_levels.plan_from_metrics(nums["close"], nums["hi52"], nums["lo52"], atr_v, nums.get("sma50"), mode)
    except plan_levels.PlanError as e:
        raise PicksError(str(e))
    b = plans["breakout"]
    pick = {"symbol": sym, "name": name or sym, "mode": mode, "segment": segment, **nums, "pattern": pattern,
            "entry": b["entry"], "stop": b["stop"], "t1": b["t1"], "t2": b["t2"], "order_type": b["order_type"],
            "note": note, "plans": plans, "cap": cap, "status": "Planning", "atr": atr_v}
    if scrip_code:
        pick["scrip_code"] = int(scrip_code)
    if ipo:
        pick["ipo"] = True
    with _LOCK:
        data = load()
        data["picks"] = [p for p in data["picks"] if p["symbol"].upper() != sym] + [pick]
        if asof:
            data["asof"] = data["checks_asof"] = str(asof)
        _save(data)
    return pick


def refresh_pick(symbol, bars, replan=False, asof=None):
    """Recompute close, 52w range, 50/150/200DMA, 200DMA a month ago and ATR from daily candles.
    Levels (entry/stop/targets) are kept unless replan=True, which rebuilds both plans from the ATR rules."""
    try:
        ind = plan_levels.indicators(bars)
    except plan_levels.PlanError as e:
        raise PicksError(str(e))
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        for k in ("close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev"):
            if ind.get(k):
                p[k] = ind[k]
        p["atr"] = ind["atr"]
        if replan:
            try:
                plans = plan_levels.plan_from_metrics(p["close"], p["hi52"], p["lo52"], p["atr"], p["sma50"], p.get("mode", "Swing"))
            except plan_levels.PlanError as e:
                raise PicksError(str(e))
            p["plans"] = plans
            b = plans["breakout"]
            p.update(entry=b["entry"], stop=b["stop"], t1=b["t1"], t2=b["t2"], order_type=b["order_type"])
        if asof:
            data["asof"] = data["checks_asof"] = str(asof)
        _save(data)
        return p


def set_rs_from_counts(symbol, above3, above6, above12, total, asof, source=""):
    """RS rating from how many listed stocks beat this one. above3/6/12 = stocks with a higher 3m/6m/12m return,
    total = stocks ranked. Each period becomes a percentile; rating = 40% 3m + 30% 6m + 30% 12m."""
    try:
        a3, a6, a12, n = (float(x) for x in (above3, above6, above12, total))
    except (TypeError, ValueError):
        raise PicksError("counts must be numbers")
    if n < 100 or min(a3, a6, a12) < 0 or max(a3, a6, a12) > n:
        raise PicksError("counts must be between 0 and total (total at least 100)")
    pct = [100.0 * (1 - a / n) for a in (a3, a6, a12)]
    rating = max(1, min(99, round(0.4 * pct[0] + 0.3 * pct[1] + 0.3 * pct[2])))
    return set_rs_rating(symbol, rating, asof, p3=pct[0], p6=pct[1], p12=pct[2],
                         source=source or "return percentile vs %d listed stocks (40/30/30)" % n)


def queue_stock(symbol, cap=None, mode="Swing", name=None, ipo=False, scrip_code=None, fno_auto=False):
    """Put a symbol in the pending list. The dashboard then fetches its candles, checks the Minervini trend template,
    and only adds it to the picks (with levels) if it qualifies; otherwise it goes to 'rejected' with the reasons."""
    sym = str(symbol).strip().upper()
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        raise PicksError("symbol must be letters/digits, e.g. KRISHANA")
    if cap and cap not in CAPS:
        raise PicksError("cap must be one of %s" % ", ".join(CAPS))
    if mode not in ("Swing", "Intraday"):
        raise PicksError("mode must be Swing or Intraday")
    with _LOCK:
        data = load()
        if any(p["symbol"].upper() == sym for p in data["picks"]):
            raise PicksError("%s is already a pick" % sym)
        pend = [x for x in data.get("pending", []) if x["symbol"] != sym]
        item = {"symbol": sym, "cap": cap, "mode": mode, "name": name or sym, "ipo": bool(ipo), "tries": 0, "error": ""}
        if fno_auto:  # F&O scan add: switch auto-trade on with a trailing stop once it qualifies
            item["fno_auto"] = True
        if scrip_code:
            item["scrip_code"] = int(scrip_code)
        data["pending"] = pend + [item]
        data["rejected"] = [x for x in data.get("rejected", []) if x["symbol"] != sym]
        _save(data)
        return item


def mark_pending_error(symbol, error):
    with _LOCK:
        data = load()
        for x in data.get("pending", []):
            if x["symbol"] == symbol:
                x["tries"] = x.get("tries", 0) + 1
                x["error"] = str(error)[:200]
        _save(data)


def clear_rejected(symbol=None):
    with _LOCK:
        data = load()
        data["rejected"] = [x for x in data.get("rejected", []) if symbol and x["symbol"] != str(symbol).upper()]
        _save(data)


def admit(item, scrip_code, bars, asof):
    """Check one pending stock against the trend template. Qualifies -> added to picks with ATR levels; otherwise
    moved to 'rejected' with the failed rules. Returns {"symbol","qualified","failed":[...]}."""
    ind = plan_levels.indicators(bars)  # raises PlanError if under 200 candles (new listings wait)
    checks = plan_levels.trend_template(ind["close"], ind["hi52"], ind["lo52"], ind["sma50"], ind["sma150"], ind["sma200"], ind["sma200_prev"])
    failed = [k for k, v in checks.items() if not v]
    sym = item["symbol"]
    with _LOCK:
        data = load()
        data["pending"] = [x for x in data.get("pending", []) if x["symbol"] != sym]
        if failed:
            data["rejected"] = [x for x in data.get("rejected", []) if x["symbol"] != sym] + [
                {"symbol": sym, "asof": asof, "failed": failed, "close": ind["close"]}]
            _save(data)
            return {"symbol": sym, "qualified": False, "failed": failed}
        plans = plan_levels.plan_from_metrics(ind["close"], ind["hi52"], ind["lo52"], ind["atr"], ind["sma50"], item.get("mode", "Swing"))
        b = plans["breakout"]
        pick = {"symbol": sym, "name": item.get("name") or sym, "mode": item.get("mode", "Swing"), "segment": "",
                **{k: ind[k] for k in ("close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev")},
                "atr": ind["atr"], "pattern": "Auto-qualified: passes all 7 trend-template rules",
                "entry": b["entry"], "stop": b["stop"], "t1": b["t1"], "t2": b["t2"], "order_type": b["order_type"],
                "note": "Added automatically. RS rating not set yet: add it with set_rs_from_counts. Check the live price first.",
                "plans": plans, "cap": item.get("cap") or "Small", "status": "Planning", "scrip_code": int(scrip_code)}
        if item.get("ipo"):
            pick["ipo"] = True
        if item.get("fno_auto"):
            import os
            pick["auto_trade"] = True
            pick["trail_pct"] = float(os.getenv("FNO_TRAIL_PCT", "5") or 5)
        data["picks"] = [p for p in data["picks"] if p["symbol"].upper() != sym] + [pick]
        data["asof"] = data["checks_asof"] = asof
        _save(data)
        return {"symbol": sym, "qualified": True, "failed": []}


SETTABLE = ("trail_pct", "auto_trade", "auto", "auto_asof", "note", "status", "scrip_code", "scrip_verified", "ipo", "pattern", "cap", "tpl_failed")


def set_fields(symbol, **fields):
    """Set a few descriptive fields on one pick (never levels). None removes the field."""
    bad = [k for k in fields if k not in SETTABLE]
    if bad:
        raise PicksError("cannot set: %s" % ", ".join(bad))
    if fields.get("cap") is not None and fields["cap"] not in CAPS:
        raise PicksError("cap must be one of %s" % ", ".join(CAPS))
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        for k, v in fields.items():
            if v is None:
                p.pop(k, None)
            else:
                p[k] = v
        _save(data)
        return p


def apply_scan(symbol, metrics=None, rs=None, asof=None, replan=False, source=""):
    """Write the scan's numbers into a pick: moving averages, 52w range, ATR and the RS rating. Entry/stop/targets stay
    as they are unless replan=True (the scheduler only passes it for auto-added picks that have not triggered)."""
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        if metrics:
            for k in DATA_FIELDS:
                if metrics.get(k):
                    p[k] = metrics[k]
            if metrics.get("atr"):
                p["atr"] = metrics["atr"]
            if replan and p.get("atr"):
                plans = plan_levels.plan_from_metrics(p["close"], p["hi52"], p["lo52"], p["atr"], p.get("sma50"), p.get("mode", "Swing"))
                p["plans"] = plans
                b = plans["breakout"]
                p.update(entry=b["entry"], stop=b["stop"], t1=b["t1"], t2=b["t2"], order_type=b["order_type"])
        if rs and rs.get("value"):
            p["rs_rating"] = {"value": int(rs["value"]), "asof": str(asof or ""), "source": source or "local bhavcopy percentile (40/30/30)",
                              **{k: rs[k] for k in ("p3", "p6", "p12") if rs.get(k) is not None}}
        if asof:
            data["asof"] = data["checks_asof"] = str(asof)
        _save(data)
        return p


def drop_pick(symbol, reason, asof=None):
    """Remove a pick and keep a short record of why (data['dropped'], newest last, max 50)."""
    with _LOCK:
        data = load()
        p = _find(data, symbol)
        data["picks"] = [x for x in data["picks"] if x["symbol"].upper() != p["symbol"].upper()]
        data["dropped"] = (data.get("dropped", []) + [{"symbol": p["symbol"], "asof": str(asof or ""), "reason": str(reason)[:200],
                                                         "cap": p.get("cap")}])[-50:]
        _save(data)
        return p


def size_position(capital, risk_pct, entry, stop):
    """Shares so a stop-out loses risk_pct of capital. Same rule as the order ticket."""
    capital, entry, stop = float(capital), float(entry), float(stop)
    risk_pct = float(risk_pct)
    if stop >= entry:
        raise PicksError("stop must be below entry")
    per_share = entry - stop
    qty = int((capital * risk_pct / 100.0) // per_share)
    return {"qty": qty, "risk_per_share": round(per_share, 2), "order_value": round(qty * entry, 2),
            "max_loss": round(qty * per_share, 2)}

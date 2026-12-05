"""Commodity futures (NSE commodity bhavcopy) with a Minervini-style trend read, charts, sizing and a dry-run engine.

Futures contracts only live a few months, so a 200-day average usually does not exist. The template used here is the
same relaxed one the daily scan uses for new listings (above the 50-day, or 20-day when shorter, average; within 15% of
the high; 20% above the low). Prices come from 5paisa candles for the front-month contract, so you must be logged in.

COMMODITY_AUTO = off | alert | dry   (default dry). Live order sending is NOT built: dry only logs what it would do.
Nothing here places an order. Educational tool, not advice."""
import datetime as dt
import json
import os
import threading
import time
from pathlib import Path

import autotrade
import nse_co
import patterns
import plan_levels
import span_margin

BASE = Path(__file__).parent
LOG_PATH = BASE / "commodity_log.json"
EXCH = os.getenv("COMMODITY_EXCH", "N")
ETYPE = os.getenv("COMMODITY_ETYPE", "D")
_lock = threading.RLock()
_cache = {"t": 0, "v": None}
_codes = {}


def mode():
    m = os.getenv("COMMODITY_AUTO", "dry").strip().lower()
    return m if m in ("off", "alert", "dry") else "dry"


def _tick(price):
    return 1.0 if price >= 1000 else 0.5 if price >= 200 else 0.05


def universe(today=None, min_days=3):
    """One contract per commodity: the nearest expiry at least `min_days` away that actually trades."""
    today = today or dt.date.today()
    best = {}
    for f in nse_co.summary().get("futures", []):
        if f.get("ex", "NSE") != "NSE":  # trading engine stays on NSE contracts
            continue
        try:
            days = (dt.date.fromisoformat(f["expiry"]) - today).days
        except ValueError:
            continue
        if days < min_days or not f.get("traded") or (f.get("volume") or 0) <= 0 or "TEST" in f["symbol"]:
            continue
        cur = best.get(f["symbol"])
        if cur is None or f["expiry"] < cur["expiry"]:
            best[f["symbol"]] = f
    out = []
    for sym, f in sorted(best.items()):
        out.append({"key": "CO_" + sym, "symbol": sym, "expiry": f["expiry"], "price": f.get("price"), "lot": f.get("lot") or 1,
                    "oi": f.get("oi"), "volume": f.get("volume"), "turnover": f.get("value")})
    return out


def metrics(bars):
    """Relaxed trend read from daily candles (oldest first). Returns (metrics, checks) or None when too short."""
    bars = [b for b in bars if b.get("close") and b.get("high") and b.get("low")]
    n = len(bars)
    if n < 30:
        return None
    c = [float(b["close"]) for b in bars]
    h = max(float(b["high"]) for b in bars[-252:])
    lo = min(float(b["low"]) for b in bars[-252:])
    trs = [max(float(bars[i]["high"]) - float(bars[i]["low"]), abs(float(bars[i]["high"]) - c[i - 1]),
               abs(float(bars[i]["low"]) - c[i - 1])) for i in range(n - 14, n)]
    k = 50 if n >= 50 else 20
    ma = sum(c[-k:]) / k
    m = {"close": c[-1], "hi52": h, "lo52": lo, "sma50": ma, "atr": sum(trs) / 14, "bars": n}
    chk = {"above_ma": c[-1] > ma, "within_15pct_of_high": c[-1] / h - 1 >= -0.15, "20pct_above_low": c[-1] / lo - 1 >= 0.20}
    return m, chk


def sizing(symbol, expiry, entry, stop, capital, risk_pct, max_lots):
    """Lots from the money you accept to lose, the SPAN margin per lot and a hard lot cap. None if data is missing."""
    try:
        cvf = span_margin.load()["cc"][symbol]["cvf"]
        margin = span_margin.calc(symbol, [{"kind": "FUT", "expiry": expiry, "strike": None, "lots": 1}])["span_margin"]
    except Exception:
        return None
    risk_lot = (entry - stop) * cvf
    if risk_lot <= 0:
        return None
    by_risk = int((capital * risk_pct / 100) // risk_lot)
    by_margin = int((capital * 0.5) // margin) if margin else 0
    lots = max(0, min(by_risk, by_margin, max_lots))
    return {"lots": lots, "risk_per_lot": round(risk_lot), "margin_per_lot": round(margin), "multiplier": cvf,
            "limited_by": "risk" if lots == by_risk else "margin" if lots == by_margin else "lot cap"}


def _code(broker, it):
    k = (it["symbol"], it["expiry"])
    if k not in _codes:
        _codes[k] = broker.fut_scrip(EXCH, ETYPE, it["symbol"], it["expiry"])
    return _codes[k]


def proxy_bars(broker, it, front_bars):
    """Longest price history available for this commodity: every listed contract is fetched and the one with the most
    daily candles is rescaled to the front contract's price level at the latest date they share. Expired contracts are
    not in the scrip master, so this is only as long as the oldest listed contract. Returns (bars, n_contracts)."""
    best, used = front_bars, 1
    front = {b["date"]: float(b["close"]) for b in front_bars}
    for f in nse_co.summary().get("futures", []):
        if f.get("ex", "NSE") != "NSE" or f["symbol"] != it["symbol"] or f["expiry"] == it["expiry"] or not f.get("traded"):
            continue
        try:
            code = _code(broker, {"symbol": f["symbol"], "expiry": f["expiry"]})
            bars = broker.history(code, 420, exch=EXCH, etype=ETYPE) if code else []
        except Exception:
            continue
        used += 1
        common = sorted(set(front) & {b["date"] for b in bars})
        if len(bars) <= len(best) or not common:
            continue
        d = common[-1]
        other = next(float(b["close"]) for b in bars if b["date"] == d)
        k = front[d] / other if other else 0
        if k > 0:
            best = [{**b, "open": b["open"] * k, "high": b["high"] * k, "low": b["low"] * k, "close": b["close"] * k} for b in bars]
    return best, used


def analyze(broker, it, capital=None, risk_pct=None, max_lots=None):
    """Daily read, levels (swing and intraday) and sizing of one contract. Adds an 'error' field instead of raising."""
    res = dict(it)
    try:
        code = _code(broker, it)
        if not code:
            res["error"] = "No scrip code found for %s %s in the 5paisa scrip master (exchange %s/%s)" % (it["symbol"], it["expiry"], EXCH, ETYPE)
            return res
        res["scrip_code"] = int(code)
        bars = broker.history(code, 420, exch=EXCH, etype=ETYPE)
        got = metrics(bars)
        if not got:
            res["error"] = "Only %d daily candles (need 30)" % len(bars)
            return res
        m, chk = got
        res["sepa"] = "relaxed"
        try:  # full 8-point trend template whenever a long enough proxy series exists (RS rating is not available for futures)
            pb, ncon = proxy_bars(broker, it, bars)
            if len(pb) >= 220:
                ind = plan_levels.indicators(pb)
                full = plan_levels.trend_template(ind["close"], ind["hi52"], ind["lo52"], ind["sma50"], ind["sma150"],
                                                  ind["sma200"], ind["sma200_prev"])
                m = {"close": m["close"], "hi52": max(m["hi52"], ind["hi52"]), "lo52": min(m["lo52"], ind["lo52"]),
                     "sma50": ind["sma50"], "atr": m["atr"], "bars": len(pb)}
                chk = full
                res["sepa"] = "full (%d candles, %d contract(s))" % (len(pb), ncon)
            else:
                res["sepa_note"] = "only %d candles across %d contract(s), full template needs 220; using the relaxed read" % (len(pb), ncon)
        except Exception as ex:
            res["sepa_note"] = "full template skipped: %s" % str(ex)[:80]
        res.update(close=round(m["close"], 2), hi52=round(m["hi52"], 2), bars=m["bars"], pass_=all(chk.values()),
                   failed=[k for k, v in chk.items() if not v], off_high_pct=round((m["close"] / m["hi52"] - 1) * 100, 1))
        t = _tick(m["close"])
        res["swing"] = plan_levels.plan_from_metrics(m["close"], m["hi52"], m["lo52"], m["atr"], m["sma50"], "Swing", t)["breakout"]
        res["intraday"] = plan_levels.plan_from_metrics(m["close"], m["hi52"], m["lo52"], m["atr"], m["sma50"], "Intraday", t)["breakout"]
        if capital:
            res["size_swing"] = sizing(it["symbol"], it["expiry"], res["swing"]["entry"], res["swing"]["stop"], capital, risk_pct, max_lots)
        f = patterns.detect(bars)
        main = next((p for p in f["patterns"] if p.get("bias") != "bearish"), None)
        res["formation"] = {"name": main["name"], "state": main["state"]} if main else None
        res["patterns"] = [{k: p.get(k) for k in ("name", "bias", "state", "trigger", "stop", "target")} for p in f["patterns"]]
        recent = {b["date"] for b in bars[-5:]}  # candlestick patterns on the last five sessions
        res["candles"] = [{"date": c["date"], "name": c["name"], "bias": c["bias"]} for c in f["candles"] if c["date"] in recent]
    except Exception as e:
        res["error"] = str(e)[:140]
    return res


def scan(broker, capital=None, risk_pct=1.0, max_lots=None, force=False):
    max_lots = max_lots or int(os.getenv("COMMODITY_MAX_LOTS", "1"))
    with _lock:
        if not force and _cache["v"] and time.time() - _cache["t"] < 300:
            return _cache["v"]
        rows = [analyze(broker, it, capital, risk_pct, max_lots) for it in universe()]
        rows.sort(key=lambda r: (not r.get("pass_"), "error" in r, -(r.get("turnover") or 0)))
        out = {"asof": dt.datetime.now().isoformat(timespec="seconds"), "mode": mode(), "exch": "%s/%s" % (EXCH, ETYPE),
               "max_lots": max_lots, "rows": rows}
        _cache.update(t=time.time(), v=out)
        return out


def chart_payload(broker, key):
    """Same shape as /api/chart/<symbol>, so the dashboard's chart and formation code can draw a commodity."""
    sym = key[3:] if key.startswith("CO_") else key
    it = next((x for x in universe() if x["symbol"] == sym), None)
    if not it:
        raise LookupError("%s is not in today's commodity list" % sym)
    code = _code(broker, it)
    if not code:
        raise LookupError("No scrip code for %s" % sym)
    bars = broker.history(code, 420, exch=EXCH, etype=ETYPE)
    if not bars:
        raise LookupError("No candles returned")
    keep = 130
    closes = [b["close"] for b in bars]

    def sma(n):
        return [round(sum(closes[max(0, i - n + 1):i + 1]) / n, 2) if i >= n - 1 else None for i in range(len(closes))][-keep:]
    out = {"symbol": key, "bars": [{"d": b["date"], "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"], "v": b["volume"]}
                                   for b in bars[-keep:]], "ma50": sma(50), "ma150": sma(150), "ma200": sma(200)}
    try:
        f = patterns.detect(bars)
        off = max(0, len(bars) - keep)
        out["patterns"], out["candles"] = [_window(p, off) for p in f["patterns"]], f["candles"]
    except Exception:
        out["patterns"], out["candles"] = [], []
    return out


def _window(p, off):
    q, lines = dict(p), []
    for x0, y0, x1, y1, lab in p["lines"]:
        if x1 == x0:
            continue
        if x0 < off:
            y0 += (y1 - y0) * (off - x0) / (x1 - x0)
            x0 = off
        if x1 > x0:
            lines.append([x0 - off, round(y0, 2), x1 - off, round(y1, 2), lab])
    q["lines"] = lines
    return q


# ----------------------------------------------------------------------------- dry-run engine
def _log(entry):
    try:
        import journal
        journal.from_signal("commodity auto", entry)
    except Exception:
        pass
    with _lock:
        try:
            rows = json.loads(LOG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = []
        rows = (rows + [entry])[-300:]
        try:
            LOG_PATH.write_text(json.dumps(rows), encoding="utf-8")
        except OSError:
            pass


def read_log():
    try:
        return json.loads(LOG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def tick_engine(broker, now=None, capital=None):
    """One pass: for every contract that passes the daily read, ask the same entry rule the equity auto-trader uses.
    Logs a 'would buy' once per contract per day. Sends nothing, whatever COMMODITY_AUTO says."""
    m = mode()
    if m == "off" or broker is None:
        return []
    now = now or dt.datetime.now()
    day = now.date().isoformat()
    seen = {(r["key"], r["day"]) for r in read_log() if r.get("kind") == "would_buy"}
    out = []
    for r in scan(broker, capital).get("rows", []):
        if not r.get("pass_") or r.get("error") or (r["key"], day) in seen:
            continue
        q = broker.quotes([r["scrip_code"]], exch=EXCH, etype=ETYPE).get(int(r["scrip_code"]))
        if not q:
            continue
        pick = {"entry": r["swing"]["entry"], "stop": r["swing"]["stop"], "order_type": "STOP_ENTRY"}
        act, limit, why = autotrade.decide(pick, q["ltp"], now)
        if act != "buy":
            continue
        e = {"kind": "would_buy", "key": r["key"], "day": day, "time": now.strftime("%H:%M:%S"), "symbol": r["symbol"],
             "expiry": r["expiry"], "ltp": q["ltp"], "limit": round(limit, 2), "stop": r["swing"]["stop"], "t1": r["swing"]["t1"],
             "t2": r["swing"]["t2"], "lots": (r.get("size_swing") or {}).get("lots"), "why": why, "sent": False}
        _log(e)
        out.append(e)
        try:
            import notifier
            notifier.notify("Commodity signal (%s, nothing sent): %s" % (m, r["symbol"]),
                            "%s %s: %s. Entry limit %.2f, stop %s, T1 %s. Lots by your risk rule: %s." % (
                                r["symbol"], r["expiry"], why, limit, e["stop"], e["t1"], e["lots"]))
        except Exception:
            pass
    return out


def watch(get_broker, interval=60):
    def loop():
        while True:
            try:
                now = dt.datetime.now()
                if now.weekday() < 5 and dt.time(9, 0) <= now.time() <= dt.time(23, 25):
                    tick_engine(get_broker(), now)
            except Exception as e:
                print("[commodity] %s" % e)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="commodity").start()

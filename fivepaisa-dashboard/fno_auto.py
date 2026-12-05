"""Dry-run auto-trader for F&O stock futures (same entry rule as the equity auto-trader and the commodity engine).

FNO_AUTO = off | alert | dry   (default dry). Live order sending is NOT built: this only logs and alerts what it
would do. Signals come from the F&O Minervini scan (fno_scan, passers with RS >= minimum); the live price is the
underlying's cash price; lots come from your risk rule, the SPAN margin per lot and FNO_MAX_LOTS (default 1).
SEPA gates on top of the trend template: a bullish pattern in a buy zone and breakout volume >= FNO_BREAKOUT_VOL_X (1.4) x the 50-day average.
Rules: weekdays 09:20-14:45, once per stock per day, at most FNO_MAX_TRADES signals a day (default 3).
Educational tool, not advice. Lot sizes change: confirm on NSE before trading."""
import datetime as dt
import json
import os
import threading
import time
from pathlib import Path

import autotrade

BASE = Path(__file__).parent
LOG_PATH = BASE / "fno_log.json"
_lock = threading.RLock()
_ACTIVE_FROM, _ACTIVE_TO = dt.time(9, 20), dt.time(14, 45)


def mode():
    m = os.getenv("FNO_AUTO", "dry").strip().lower()
    return m if m in ("off", "alert", "dry") else "dry"


def _log(entry):
    try:
        import journal
        journal.from_signal("F&O auto", entry)
    except Exception:
        pass
    with _lock:
        rows = read_log()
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


def lots_for(symbol, entry, stop, capital, risk_pct, max_lots, today=None):
    """Lots from the money you accept to lose and the SPAN margin per lot of the nearest usable monthly future.
    Returns None when SPAN data for the stock is missing (then nothing is sized, signal is still logged)."""
    import span_margin
    today = today or dt.date.today()
    try:
        cvf = span_margin.load()["cc"][symbol]["cvf"]
        exps = [e for e in span_margin.contracts(symbol)["futures"] if (dt.date.fromisoformat(e) - today).days >= 3]
        if not exps:
            return None
        expiry = exps[0]
        margin = span_margin.calc(symbol, [{"kind": "FUT", "expiry": expiry, "strike": None, "lots": 1}])["span_margin"]
    except Exception:
        return None
    risk_lot = (entry - stop) * cvf
    if risk_lot <= 0:
        return None
    by_risk = int((capital * risk_pct / 100) // risk_lot)
    by_margin = int((capital * 0.5) // margin) if margin else 0
    lots = max(0, min(by_risk, by_margin, max_lots))
    return {"lots": lots, "lot_size": cvf, "expiry": expiry, "risk_per_lot": round(risk_lot),
            "margin_per_lot": round(margin),
            "limited_by": "risk" if lots == by_risk else "margin" if lots == by_margin else "lot cap"}


VOL_X = float(os.getenv("FNO_BREAKOUT_VOL_X", "1.4"))  # SEPA: breakout volume at least 40% above the 50-day average


def day_fraction(now):
    """Share of the 09:15-15:30 session that has passed, floored so early-morning volume is not over-projected."""
    mins = (now.hour * 60 + now.minute) - (9 * 60 + 15)
    return min(1.0, max(mins / 375.0, 0.15))


def sepa_gate(symbol, q, now, ds=None):
    """The two SEPA parts the trend template does not cover. Returns (ok, notes, info).
    Pattern: a non-bearish base/flag/cup/etc. in 'forming' or 'breakout' state (not 'extended'). Volume: projected
    full-day volume vs the 50-day average, when 5paisa sends volume; unknown volume does not block, it is flagged."""
    import patterns
    import scanner
    ds = ds or scanner.load_dataset()
    bars = scanner.bars_of(ds, symbol, 300)
    notes, info = [], {}
    if len(bars) < 60:
        return False, ["not enough daily history"], info
    good = [p for p in patterns.detect(bars).get("patterns", [])
            if p.get("bias") != "bearish" and p.get("state") in ("forming", "breakout")]
    info["pattern"] = good[0]["name"] if good else None
    if not good:
        return False, ["no bullish base or pattern in a buy zone"], info
    vols = [float(b["volume"] or 0) for b in bars[-50:]]
    avg = sum(vols) / len(vols) if vols else 0
    vol = (q or {}).get("volume")
    if vol and avg:
        pace = vol / day_fraction(now) / avg
        info["vol_pace_x"] = round(pace, 2)
        if pace < VOL_X:
            return False, ["volume pace %.2fx the 50-day average, needs %.1fx" % (pace, VOL_X)], info
        notes.append("volume pace %.2fx" % pace)
    else:
        info["vol_pace_x"] = None
        notes.append("volume unverified (no feed volume)")
    notes.append("pattern: %s" % info["pattern"])
    return True, notes, info


def tick_engine(broker, now=None, capital=None, risk_pct=1.0, rows=None):
    """One pass. Returns the signals logged. Sends nothing, whatever FNO_AUTO says."""
    m = mode()
    now = now or dt.datetime.now()
    if m == "off" or broker is None or now.weekday() >= 5 or not (_ACTIVE_FROM <= now.time() <= _ACTIVE_TO):
        return []
    day = now.date().isoformat()
    log = read_log()
    seen = {r["symbol"] for r in log if r.get("kind") == "would_buy" and r.get("day") == day}
    max_trades = int(os.getenv("FNO_MAX_TRADES", "3"))
    if len(seen) >= max_trades:
        return []
    if rows is None:
        import fno_scan
        rows = fno_scan.scan().get("fno_pass", [])
    max_lots = int(os.getenv("FNO_MAX_LOTS", "1"))
    out = []
    for r in rows:
        if len(seen) + len(out) >= max_trades:
            break
        if r["symbol"] in seen or not r.get("entry") or not r.get("stop"):
            continue
        try:
            code = broker.scrip_code(r["symbol"])
            q = broker.quotes([int(code)]).get(int(code))
        except Exception:
            continue
        if not q or not q.get("ltp"):
            continue
        act, limit, why = autotrade.decide({"entry": r["entry"], "stop": r["stop"], "order_type": "STOP_ENTRY"}, q["ltp"], now)
        if act != "buy":
            continue
        try:
            ok, snotes, sinfo = sepa_gate(r["symbol"], q, now)
        except Exception as ex:
            ok, snotes, sinfo = False, ["SEPA check failed: %s" % str(ex)[:80]], {}
        if not ok:
            continue
        why = why + "; " + "; ".join(snotes)
        sz = lots_for(r["symbol"], limit, r["stop"], capital, risk_pct, max_lots) if capital else None
        e = {"kind": "would_buy", "day": day, "time": now.strftime("%H:%M:%S"), "symbol": r["symbol"], "ltp": q["ltp"],
             "limit": round(limit, 2), "stop": r["stop"], "t1": r.get("t1"), "t2": r.get("t2"), "size": sz,
             "lots": (sz or {}).get("lots"), "why": why, "sepa": sinfo, "sent": False}
        _log(e)
        out.append(e)
        try:  # option on the same stock (own switch OPT_AUTO, dry unless you set it live)
            import options_auto
            options_auto.handle(broker, e)
        except Exception as ex:
            print("[options_auto] %s" % ex)
        try:
            import notifier
            notifier.notify("F&O signal (%s, nothing sent): %s" % (m, r["symbol"]),
                            "%s future: %s. Underlying limit %.2f, stop %s, T1 %s. Lots by your risk rule: %s." % (
                                r["symbol"], why, limit, e["stop"], e["t1"], e["lots"] if sz else "n/a (no SPAN data)"))
        except Exception:
            pass
    return out


def watch(get_broker, get_capital, risk_pct=1.0, interval=60):
    def loop():
        while True:
            try:
                tick_engine(get_broker(), dt.datetime.now(), get_capital(), risk_pct)
            except Exception as e:
                print("[fno_auto] %s" % e)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="fno_auto").start()

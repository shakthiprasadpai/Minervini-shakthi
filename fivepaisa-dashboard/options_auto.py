"""Automatic option buying from the F&O stock signals (NSE and BSE).

When the F&O auto engine logs a bullish signal for a stock, buy ONE LOT of that stock's call option at the ATM strike
(or ITM/OTM if OPT_MONEY says so), using the nearest expiry at least OPT_MIN_DAYS away.

OPT_AUTO = off | dry | live    (default dry: logs and alerts only; live also needs LIVE_TRADING=yes)
OPT_EXCH = N | B | NB          (default N: NSE; NB tries NSE first, then BSE)
OPT_MONEY = ATM | ITM1 | ITM2 | OTM1 | OTM2   (default ATM)
OPT_MAX_LOTS (1), OPT_MAX_TRADES a day (3), OPT_MIN_DAYS (3)
Premium risk: the stop sits OPT_STOP_PCT (30) below the premium and trails OPT_TRAIL_PCT (20); the order is refused when
that loss would exceed MAX_RISK_PCT of your capital or the order value exceeds MAX_ORDER_VALUE.
Educational tool, not advice. Options can lose the whole premium.
"""
import datetime as dt
import json
import os
import threading
from pathlib import Path

import options_atm

LOG_PATH = Path(__file__).with_name("options_log.json")
_lock = threading.RLock()
EXEC = None  # set by app.py: callable(broker, sym, exch, cp, expiry, level, lots, auto) -> dict


def mode():
    m = os.getenv("OPT_AUTO", "dry").strip().lower()
    return m if m in ("off", "dry", "live") else "dry"


def read_log():
    try:
        return json.loads(LOG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _log(rec):
    with _lock:
        rows = (read_log() + [rec])[-300:]
        try:
            LOG_PATH.write_text(json.dumps(rows), encoding="utf-8")
        except OSError:
            pass


def handle(broker, sig):
    """Called once per new F&O signal. Returns the log record, or None."""
    m = mode()
    if m == "off" or broker is None or EXEC is None:
        return None
    sym, today = sig.get("symbol"), dt.date.today().isoformat()
    rows = read_log()
    if any(r.get("symbol") == sym and r.get("day") == today and r.get("kind") != "skipped" for r in rows):
        return None
    if len({r["symbol"] for r in rows if r.get("day") == today and r.get("kind") in ("would_buy", "bought")}) >= int(os.getenv("OPT_MAX_TRADES", "3")):
        return None
    level = os.getenv("OPT_MONEY", "ATM").upper()
    lots = max(1, min(int(os.getenv("OPT_MAX_LOTS", "1")), 10))
    last = None
    for exch in [c for c in os.getenv("OPT_EXCH", "N").upper() if c in "NB"] or ["N"]:
        try:
            res = EXEC(broker, sym, exch, "CE", None, level, lots, True, dry=(m == "dry"))
        except Exception as e:
            last = {"kind": "skipped", "day": today, "symbol": sym, "exch": exch, "why": str(e)[:140]}
            continue
        rec = {"kind": "would_buy" if m == "dry" else "bought", "day": today, "time": dt.datetime.now().strftime("%H:%M:%S"),
               "symbol": sym, "exch": exch, "mode": m, **{k: res.get(k) for k in ("contract", "strike", "expiry", "spot", "premium", "limit", "lots", "qty", "stop", "cost", "sent", "message")}}
        _log(rec)
        try:
            import journal
            journal.entry("options auto", sym, "%s %s %s: %s" % ("DRY-RUN" if m == "dry" else "Bought", res.get("contract"), "1 lot" if lots == 1 else "%d lots" % lots, res.get("message", "")), mode=m)
        except Exception:
            pass
        try:
            import notifier
            notifier.notify("Option %s: %s" % ("signal (dry-run)" if m == "dry" else "order", res.get("contract")), res.get("message", ""))
        except Exception:
            pass
        return rec
    if last:
        _log(last)
    return last

"""5paisa trade dashboard - local Flask backend.

Run:  python app.py      then open http://127.0.0.1:5000

Modes (shown as a badge in the UI):
  MOCK     MOCK_BROKER=1               fake broker, nothing leaves your machine
  DRY-RUN  default                     real 5paisa login + portfolio, but NO orders are sent
  LIVE     LIVE_TRADING=yes in .env    real orders are sent

Order flow for a long trade:
  1. place the ENTRY order (limit / market / breakout-trigger)
  2. a watcher thread polls the order book until the entry is fully executed
  3. only then place the STOP-LOSS sell order (SL-limit, trigger = your stop)
A stop is never sent before the entry fills (an early intraday SELL would open a short).
"""
import datetime as dt
import math
import os
import json
import re
import threading
import time
import uuid
from functools import wraps
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
except ImportError:
    pass

from flask import Flask, jsonify, request, send_from_directory

from broker import BrokerError, make_broker
import notifier
import picks_store

BASE = Path(__file__).parent
app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/static")

if os.getenv("MOCK_BROKER") == "1":
    MODE = "MOCK"
elif os.getenv("LIVE_TRADING", "no").strip().lower() == "yes":
    MODE = "LIVE"
else:
    MODE = "DRY-RUN"

# LIVE_CONFIRM=yes brings back the "type the symbol" step before a live order. Default: order goes out directly.
LIVE_CONFIRM = os.getenv("LIVE_CONFIRM", "no").strip().lower() in ("1", "yes", "true", "on")
MAX_RISK_PCT = float(os.getenv("MAX_RISK_PCT", "2"))          # per trade, % of capital
MAX_ORDER_VALUE = float(os.getenv("MAX_ORDER_VALUE", "200000"))  # rupees per order
SL_BUFFER_PCT = float(os.getenv("SL_LIMIT_BUFFER_PCT", "0.5"))   # SL-limit price gap below trigger
POLL_SECS = float(os.getenv("FILL_POLL_SECS", "5"))
WATCH_TIMEOUT = float(os.getenv("FILL_WATCH_TIMEOUT_SECS", str(4 * 3600)))
TRAIL_POLL_SECS = float(os.getenv("TRAIL_POLL_SECS", "15"))
_te = os.getenv("TRAIL_END_INTRADAY", "15:25").split(":")  # intraday trailing runs to 15:15 when auto square-off is on, otherwise to this time
TRAIL_END_INTRADAY = dt.time(int(_te[0]), int(_te[1]))              # how often the trailing watcher checks the price
TRAIL_MIN_STEP_PCT = float(os.getenv("TRAIL_MIN_STEP_PCT", "0.25"))      # only move the stop when it rises by at least this % (avoids order spam)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

STATE = {"broker": None, "client_code": None}
SCRIPS = {}  # symbol -> NSE scrip code, resolved once


def pick_scrip(symbol):
    """Scrip code saved for this symbol in picks.json, so orders don't depend on the name search."""
    try:
        import picks_store

        for p in picks_store.load()["picks"]:
            if p["symbol"].upper() == str(symbol).upper() and p.get("scrip_code") and p.get("scrip_verified") is not False:
                return int(p["scrip_code"])
    except Exception:
        pass
    return None
TRADES = {}
TLOCK = threading.RLock()


# ----------------------------------------------------------------------- helpers
def now_ist():
    return dt.datetime.now(IST)


def tick(x):
    return round(round(float(x) / 0.05) * 0.05, 2)


def sends_orders():
    return MODE in ("MOCK", "LIVE")


def bad(msg, code=400):
    return jsonify({"error": msg}), code


@app.before_request
def guard():
    if request.method == "POST":
        if request.headers.get("X-Requested-With") != "fetch":
            return bad("Missing X-Requested-With header", 403)
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            return bad("Cross-origin request blocked", 403)


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if STATE["broker"] is None:
            return bad("Not logged in", 401)
        return fn(*a, **k)

    return wrapper


def resp_ok(resp):
    return isinstance(resp, dict) and str(resp.get("Status")) == "0"


def resp_msg(resp):
    if isinstance(resp, dict):
        return str(resp.get("Message") or resp)
    return "no response from broker" if resp is None else str(resp)


def order_ids(resp):
    ids = set()
    if isinstance(resp, dict):
        for k in ("BrokerOrderID", "BrokerOrderId", "ExchOrderID", "RemoteOrderID"):
            v = resp.get(k)
            if v not in (None, "", 0, "0"):
                ids.add(str(v))
    return ids


def find_order(orders, ids):
    """Match an order-book row by any known id (key names compared case-insensitively)."""
    for o in orders or []:
        low = {str(k).lower(): v for k, v in o.items()}
        for k in ("brokerorderid", "exchorderid", "remoteorderid"):
            if str(low.get(k)) in ids:
                return o
    return None


def classify(o):
    """filled | rejected | cancelled | pending | unknown"""
    if o is None:
        return "unknown"
    low = {str(k).lower(): v for k, v in o.items()}
    st = str(low.get("orderstatus") or low.get("status") or "").lower()
    if "reject" in st:
        return "rejected"
    if "cancel" in st:
        return "cancelled"
    if "partial" in st:
        return "pending"
    if "executed" in st or "complete" in st or "traded" in st:
        return "filled"
    return "pending"


def exch_id(o):
    for k, v in (o or {}).items():
        if str(k).lower() == "exchorderid" and v not in (None, "", 0, "0"):
            return str(v)
    return None


ALERT_OK = ("Entry order accepted", "Entry order fully executed", "Stop-loss SELL placed")
ALERT_WARN = ("Stop-loss executed", "Intraday session ending", "Entry not filled in time")


def log(t, msg, level="info"):
    with TLOCK:
        t["steps"].append({"t": now_ist().strftime("%H:%M:%S"), "msg": msg, "level": level})
    try:
        import journal
        journal.from_trade_step(t, msg, level)
        journal.close_summary(t, msg)
    except Exception:
        pass
    # Real trades only (not dry runs): push errors and the key events to Telegram / e-mail.
    try:
        if t.get("status") != "DRY_RUN" and not msg.startswith("DRY-RUN") and (
                level == "error" or (level == "ok" and msg.startswith(ALERT_OK)) or (level == "warn" and msg.startswith(ALERT_WARN))):
            p = t.get("params") or {}
            head = "%s %s %s" % ({"error": "ALERT", "warn": "NOTE", "ok": "OK"}[level], p.get("mode", ""), p.get("symbol", ""))
            notifier.notify(head.strip(), "%s\nTrade %s | %s | status %s" % (msg, t.get("tag", ""), t.get("mode", ""), t.get("status", "")))
    except Exception:
        pass


def payload(side, scrip, qty, price, intraday, trigger=0.0, tag=""):
    """Every field is set explicitly: the SDK reuses one request body between calls, so a field
    left out here (e.g. a stop-loss flag from the previous order) would leak into this order."""
    return {
        "OrderType": side,
        "Exchange": "N",
        "ExchangeType": "C",
        "ScripCode": int(scrip),
        "Qty": int(qty),
        "Price": float(price),
        "IsIntraday": bool(intraday),
        "IsStopLossOrder": trigger > 0,
        "StopLossPrice": float(trigger),
        "DisQty": 0,
        "IOCOrder": False,
        "RemoteOrderID": tag,
    }


# ----------------------------------------------------------------------- validation
def parse_trail(body, ref_price=None):
    tt = str(body.get("trail_type") or "").strip().upper()
    if tt in ("", "OFF", "NONE"):
        return None
    if tt not in ("PCT", "AMT"):
        raise ValueError("Trail type must be PCT or AMT")
    try:
        v = float(body.get("trail"))
    except (TypeError, ValueError):
        raise ValueError("Enter the trailing distance")
    if tt == "PCT" and not (0.1 <= v <= 50):
        raise ValueError("Trail percent must be between 0.1 and 50")
    if tt == "AMT" and not v > 0:
        raise ValueError("Trail amount must be positive")
    if tt == "AMT" and ref_price and v >= ref_price:
        raise ValueError("Trail amount must be less than the price")
    return {"type": tt, "value": v}


def normalize(body):
    try:
        symbol = str(body.get("symbol", "")).strip().upper()
        if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", symbol):
            raise ValueError("Invalid symbol")
        mode = body.get("mode")
        if mode not in ("Swing", "Intraday"):
            raise ValueError("Mode must be Swing or Intraday")
        otype = body.get("order_type")
        if otype not in ("LIMIT", "MARKET", "STOP_ENTRY"):
            raise ValueError("Order type must be LIMIT, MARKET or STOP_ENTRY")
        qty = int(body.get("qty"))
        entry = float(body.get("entry"))
        stop = float(body.get("stop"))
        capital = float(body.get("capital"))
    except (TypeError, ValueError) as e:
        raise ValueError(str(e) if str(e) and "invalid literal" not in str(e) else "Check the numbers in the order ticket")
    if qty <= 0 or entry <= 0 or stop <= 0 or capital <= 0:
        raise ValueError("Quantity, entry, stop and capital must be positive")
    if stop >= entry:
        raise ValueError("Stop-loss must be below entry (long trades only)")
    risk = (entry - stop) * qty
    if risk / capital * 100 > MAX_RISK_PCT + 1e-9:
        raise ValueError("Risk %.2f%% of capital exceeds the MAX_RISK_PCT limit of %.2f%%" % (risk / capital * 100, MAX_RISK_PCT))
    if qty * entry > MAX_ORDER_VALUE:
        raise ValueError("Order value %.0f exceeds MAX_ORDER_VALUE %.0f" % (qty * entry, MAX_ORDER_VALUE))
    trail = parse_trail(body, entry)
    sc = body.get("scrip_code")
    return {
        "symbol": symbol, "mode": mode, "order_type": otype, "qty": qty,
        "entry": tick(entry), "stop": tick(stop), "capital": capital,
        "scrip_code": int(sc) if str(sc or "").isdigit() else None,
        "confirm": str(body.get("confirm", "")).strip().upper(),
        "risk": round(risk, 2), "trail": trail,
    }


# ----------------------------------------------------------------------- stop-loss + watcher
def sl_limit(trigger):
    return tick(trigger * (1 - SL_BUFFER_PCT / 100))


def next_tag(trade, kind):
    trade["seq"] = trade.get("seq", 0) + 1
    return trade["tag"] + kind + ("" if trade["seq"] == 1 else str(trade["seq"]))


def _seg(trade, pl):
    """Futures trades carry their own exchange/segment; everything else stays on the cash segment as before."""
    if trade.get("exch"):
        pl["Exchange"], pl["ExchangeType"] = trade["exch"], trade["etype"]
    return pl


def _ltp(trade, broker):
    if trade.get("exch"):
        q = broker.quotes([int(trade["scrip"])], exch=trade["exch"], etype=trade["etype"]).get(int(trade["scrip"]))
        return (q or {}).get("ltp")
    return broker.ltp(trade["scrip"])


def place_stop(trade, broker, trigger=None, replacing=False):
    """Place a SELL SL-limit order for the trade's quantity. On success the trade's stop becomes `trigger`."""
    p = trade["params"]
    trigger = tick(p["stop"] if trigger is None else trigger)
    limit = sl_limit(trigger)
    pl = _seg(trade, payload("S", trade["scrip"], p["qty"], limit, p["mode"] == "Intraday", trigger, next_tag(trade, "S")))
    for attempt in range(1, 4):
        try:
            resp = broker.place(**pl)
        except Exception as e:  # network / SDK errors
            resp = {"Status": -1, "Message": str(e)}
        if resp_ok(resp):
            trade["sl_ids"] = order_ids(resp) | {pl["RemoteOrderID"]}
            p["stop"] = trigger
            trade["status"] = "TRAILING" if trade.get("trail") else "ACTIVE_WITH_STOP"
            log(trade, "Stop-loss SELL placed: trigger %.2f, limit %.2f, qty %d" % (trigger, limit, p["qty"]), "ok")
            return True
        log(trade, "Stop-loss attempt %d failed: %s" % (attempt, resp_msg(resp)), "warn")
        time.sleep(min(POLL_SECS, 2))
    trade["status"] = "STOP_FAILED"
    if replacing:
        log(trade, "STOP-LOSS COULD NOT BE REPLACED after the old one was cancelled. You have NO stop: place one manually in 5paisa NOW.", "error")
    else:
        log(trade, "ENTRY FILLED BUT STOP-LOSS COULD NOT BE PLACED. Place a stop manually in 5paisa NOW.", "error")
    return False


# ----------------------------------------------------------------------- trailing stop
def market_open():
    n = now_ist()
    return n.weekday() < 5 and dt.time(9, 15) <= n.time() <= dt.time(15, 30)


def trail_level(tr, high):
    """Stop trigger implied by the highest price seen so far."""
    return tick(high * (1 - tr["value"] / 100)) if tr["type"] == "PCT" else tick(high - tr["value"])


def trail_text(tr):
    return ("%.2f%%" % tr["value"]) if tr["type"] == "PCT" else ("Rs %.2f" % tr["value"])


def start_trailing(trade, broker):
    threading.Thread(target=trail_loop, args=(trade, broker), daemon=True).start()


def move_stop(trade, broker, new, old_order):
    with trade.setdefault("xlock", threading.RLock()):
        if trade.get("closed"):
            return
        return _move_stop(trade, broker, new, old_order)


def _move_stop(trade, broker, new, old_order):
    """Raise the stop: cancel the old SL order, then place the new one. The stop only ever moves UP."""
    p = trade["params"]
    old = p["stop"]
    if not sends_orders():
        p["stop"] = new
        log(trade, "DRY-RUN: would raise stop %.2f -> %.2f (high %.2f). Nothing sent." % (old, new, trade["trail"]["high"]), "warn")
        return
    eid = exch_id(old_order)
    if not eid:
        log(trade, "Cannot raise the stop yet: the order book has no exchange id for the current stop", "warn")
        return
    try:
        resp = broker.cancel(eid)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if not resp_ok(resp):
        log(trade, "Could not cancel the old stop (%s). It stays at %.2f." % (resp_msg(resp), old), "warn")
        return
    log(trade, "Raising stop %.2f -> %.2f (high %.2f)" % (old, new, trade["trail"]["high"]))
    place_stop(trade, broker, new, replacing=True)


def trail_loop(trade, broker):
    p, tr = trade["params"], trade["trail"]
    sim = not sends_orders()
    intraday = p["mode"] == "Intraday"
    log(trade, "Trailing stop on: %s below the highest price. Checking every %ds." % (trail_text(tr), TRAIL_POLL_SECS))
    while not trade["cancel"].wait(TRAIL_POLL_SECS):
        if trade.get("closed"):
            return
        if MODE != "MOCK" and not market_open():
            continue
        if intraday and MODE != "MOCK" and now_ist().time() >= (SQUARE_OFF_AT if (trade.get("xit") or {}).get("square") else TRAIL_END_INTRADAY):
            trade["status"] = "SESSION_ENDED"
            log(trade, "Intraday session ending: trailing stopped. Square off or keep the last stop (%.2f)." % p["stop"], "warn")
            return
        o = None
        if not sim:
            try:
                o = find_order(broker.orders(), trade["sl_ids"])
            except Exception as e:
                log(trade, "Order-book check failed: %s" % e, "warn")
            st = classify(o)
            if st == "filled":
                trade["status"] = "STOPPED_OUT"
                log(trade, "Stop-loss executed at the exchange. Trade closed.", "warn")
                return
            if st in ("rejected", "cancelled"):
                trade["status"] = "STOP_LOST"
                log(trade, "The stop-loss order is %s at the broker. Trailing stopped. Place a stop manually in 5paisa NOW." % st, "error")
                return
        try:
            ltp = _ltp(trade, broker)
        except Exception as e:
            log(trade, "Price check failed: %s" % e, "warn")
            continue
        if not ltp:
            continue
        if ltp <= p["stop"]:
            if sim:
                trade["status"] = "DRY_STOPPED"
                log(trade, "DRY-RUN: price %.2f hit the stop %.2f. A real stop would have fired." % (ltp, p["stop"]), "warn")
                return
            continue  # the real stop order handles it
        tr["high"] = max(tr["high"], ltp)
        new = trail_level(tr, tr["high"])
        if new >= ltp or new < p["stop"] * (1 + TRAIL_MIN_STEP_PCT / 100):
            continue
        move_stop(trade, broker, new, o)
        if trade["status"] == "STOP_FAILED":
            return
    if trade.get("closed"):
        return
    trade["status"] = "TRAIL_STOPPED"
    log(trade, "Trailing stopped by you. The last stop-loss (%.2f) stays at the broker." % p["stop"], "warn")


def watch_entry(trade, broker):
    deadline = time.time() + WATCH_TIMEOUT
    last = None
    while time.time() < deadline and not trade["cancel"].is_set():
        try:
            last = find_order(broker.orders(), trade["entry_ids"]) or last
        except Exception as e:
            log(trade, "Order-book check failed: %s" % e, "warn")
            last = None
        state = classify(last)
        if state == "filled":
            log(trade, "Entry order fully executed", "ok")
            if place_stop(trade, broker):
                if trade.get("trail"):
                    start_trailing(trade, broker)
                if trade.get("tp_pct"):
                    threading.Thread(target=_tp_loop, args=(trade, broker), daemon=True).start()
                if trade.get("xit"):
                    threading.Thread(target=exit_loop, args=(trade, broker), daemon=True).start()
            return
        if state in ("rejected", "cancelled"):
            trade["status"] = state.upper()
            log(trade, "Entry order %s - no stop placed" % state, "error" if state == "rejected" else "warn")
            return
        trade["cancel"].wait(POLL_SECS)
    if trade["cancel"].is_set():
        log(trade, "Watcher stopped by you. No stop-loss will be placed automatically.", "warn")
        trade["status"] = "WATCH_STOPPED"
        return
    # timeout: do not leave an unwatched entry order alive
    eid = exch_id(last)
    if eid:
        try:
            broker.cancel(eid)
            log(trade, "Entry not filled in time - order cancelled", "warn")
            trade["status"] = "EXPIRED_CANCELLED"
            return
        except Exception as e:
            log(trade, "Could not cancel the unfilled entry: %s" % e, "error")
    trade["status"] = "EXPIRED"
    log(trade, "Entry not filled in time. Check the order book and cancel it if it is still open.", "error")


# ----------------------------------------------------------------------- automatic exits: targets and intraday square-off
EXIT_POLL_SECS = float(os.getenv("EXIT_POLL_SECS", "15"))
SQUARE_OFF_AT = dt.time(15, 15)


def _stop_order(trade, broker):
    try:
        return find_order(broker.orders(), trade["sl_ids"])
    except Exception as e:
        log(trade, "Order-book check failed: %s" % e, "warn")
        return None


def sell_market(trade, broker, qty, why):
    """Cancel the resting stop (so the shares are free), sell `qty` at market, return True when 5paisa accepted it."""
    p = trade["params"]
    pl = _seg(trade, payload("S", trade["scrip"], qty, 0, p["mode"] == "Intraday", 0, next_tag(trade, "X")))
    try:
        resp = broker.place(**pl)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if resp_ok(resp):
        log(trade, "%s: SELL %d at market sent" % (why, qty), "ok")
        return True
    log(trade, "%s: SELL %d rejected: %s" % (why, qty, resp_msg(resp)), "error")
    return False


def cancel_stop(trade, broker):
    """True when no live stop remains (cancelled now, or already gone)."""
    o = _stop_order(trade, broker)
    st = classify(o) if o else None
    if st in ("cancelled", "rejected"):
        return True
    if st == "filled":
        trade["status"], trade["closed"] = "STOPPED_OUT", True
        log(trade, "Stop-loss executed at the exchange. Trade closed.", "warn")
        return False
    eid = exch_id(o)
    if not eid:
        log(trade, "Cannot cancel the stop: no exchange id in the order book yet", "warn")
        return False
    try:
        resp = broker.cancel(eid)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if resp_ok(resp):
        return True
    log(trade, "Could not cancel the stop (%s)" % resp_msg(resp), "warn")
    return False


def exit_everything(trade, broker, status, why):
    p = trade["params"]
    if not cancel_stop(trade, broker):
        return False
    if not sell_market(trade, broker, p["qty"], why):
        place_stop(trade, broker, p["stop"], replacing=True)  # keep protection if the sell failed
        return False
    trade["status"], trade["closed"] = status, True
    trade["cancel"].set()
    log(trade, "Position closed (%s)." % why, "ok")
    return True


def take_partial(trade, broker, price):
    """Target 1: sell half, move the stop on the rest up to the entry price (cost)."""
    p = trade["params"]
    half = p["qty"] // 2
    if half < 1:
        xit = trade["xit"]
        xit["t1_done"] = True
        log(trade, "Target 1 %.2f reached. Only %d share: nothing to sell yet, waiting for target 2." % (price, p["qty"]), "ok")
        return
    if not cancel_stop(trade, broker):
        return
    keep = p["qty"] - half
    if not sell_market(trade, broker, half, "Target 1 %.2f" % price):
        p_qty = p["qty"]
        place_stop(trade, broker, p["stop"], replacing=True)
        p["qty"] = p_qty
        return
    p["qty"] = keep
    trade["xit"]["t1_done"] = True
    new_stop = max(p["stop"], tick(p["entry"]))
    log(trade, "Half sold at target 1. Stop on the remaining %d moves to cost %.2f." % (keep, new_stop), "ok")
    place_stop(trade, broker, new_stop, replacing=True)


def exit_loop(trade, broker):
    xit = trade["xit"]
    p = trade["params"]
    intraday = p["mode"] == "Intraday"
    log(trade, "Auto-exit on: target 1 %s (sell half, stop to cost), target 2 %s (sell rest)%s." % (
        xit.get("t1") or "-", xit.get("t2") or "-", ", square-off at 15:15" if intraday and xit.get("square") else ""))
    while not trade["cancel"].wait(EXIT_POLL_SECS):
        if trade.get("closed") or trade["status"] in ("STOPPED_OUT", "STOP_LOST", "STOP_FAILED", "TRAIL_STOPPED"):
            return
        if MODE != "MOCK" and not market_open():
            continue
        with trade.setdefault("xlock", threading.RLock()):
            if trade.get("closed"):
                return
            if MODE != "MOCK":
                st = classify(_stop_order(trade, broker))
                if st == "filled":
                    trade["status"], trade["closed"] = "STOPPED_OUT", True
                    log(trade, "Stop-loss executed at the exchange. Trade closed.", "warn")
                    return
            if intraday and xit.get("square") and MODE != "MOCK" and now_ist().time() >= SQUARE_OFF_AT:
                if exit_everything(trade, broker, "SQUARED_OFF", "Intraday square-off"):
                    return
                continue
            try:
                ltp = _ltp(trade, broker)
            except Exception as e:
                log(trade, "Price check failed: %s" % e, "warn")
                continue
            if not ltp:
                continue
            t1, t2 = xit.get("t1"), xit.get("t2")
            if t2 and ltp >= t2:
                if exit_everything(trade, broker, "EXITED_T2", "Target 2 %.2f" % t2):
                    return
            elif t1 and ltp >= t1 and not xit.get("t1_done"):
                take_partial(trade, broker, t1)


# ----------------------------------------------------------------------- routes
@app.get("/")
def index():
    return send_from_directory(BASE / "static", "index.html")


@app.get("/api/session")
def session():
    return jsonify({
        "logged_in": STATE["broker"] is not None,
        "client_code": STATE["client_code"],
        "mode": MODE,
        "live_confirm": LIVE_CONFIRM,
        "broker": getattr(STATE["broker"], "name", None),
        "limits": {"max_risk_pct": MAX_RISK_PCT, "max_order_value": MAX_ORDER_VALUE, "sl_buffer_pct": SL_BUFFER_PCT},
    })


@app.post("/api/login")
def login():
    body = request.get_json(silent=True) or {}
    code, pin = (str(body.get(k, "")).strip() for k in ("client_code", "pin"))
    totp = str(body.get("totp", "")).strip()
    if not (code and totp and pin):
        return bad("Client code, TOTP and PIN are required")
    try:
        broker = make_broker()
        broker.login(code, totp, pin)
    except BrokerError as e:
        return bad(str(e), 401)
    except Exception as e:
        return bad("Login error: %s" % e, 500)
    with TLOCK:
        STATE["broker"], STATE["client_code"] = broker, code
    return session()


@app.get("/api/login/oauth-url")
def oauth_url():
    try:
        broker = make_broker()
        with TLOCK:
            STATE["pending"] = broker
        return jsonify({"url": broker.oauth_url(request.host_url.rstrip("/") + "/")})
    except BrokerError as e:
        return bad(str(e), 400)
    except Exception as e:  # SDK import/init errors must reach the page as JSON, not an HTML 500
        return bad("Login setup error: %s: %s" % (type(e).__name__, e), 500)


@app.post("/api/login/token")
def login_token():
    body = request.get_json(silent=True) or {}
    tok = str(body.get("request_token", "")).strip()
    if "RequestToken=" in tok:  # allow pasting the whole address bar
        tok = tok.split("RequestToken=", 1)[1].split("&", 1)[0]
    if not tok:
        return bad("Paste the RequestToken")
    try:
        with TLOCK:
            broker = STATE.get("pending")
        broker = broker or make_broker()
        broker.login_token(tok)
    except BrokerError as e:
        return bad(str(e), 401)
    except Exception as e:
        return bad("Login error: %s" % e, 500)
    with TLOCK:
        STATE["broker"], STATE["client_code"], STATE["pending"] = broker, broker.client_code, None
    return session()


@app.post("/api/logout")
def logout():
    with TLOCK:
        for t in TRADES.values():
            t["cancel"].set()
        STATE["broker"], STATE["client_code"] = None, None
    return jsonify({"logged_in": False, "note": "Watchers stopped. Orders already at the broker are untouched."})


@app.get("/api/health")
def health():
    """No login needed, no secrets: lets the MCP server see whether the dashboard is up and in which mode."""
    with TLOCK:
        logged_in = STATE["broker"] is not None
    return jsonify({"ok": True, "mode": session().get_json().get("mode"), "logged_in": logged_in})


@app.get("/api/picks")
@login_required
def picks():
    import picks_store

    data = picks_store.load()
    for p in data["picks"]:
        risk = p["entry"] - p["stop"]
        p["risk_per_share"] = round(risk, 2)
        p["rr1"] = round((p["t1"] - p["entry"]) / risk, 2)
        p["rr2"] = round((p["t2"] - p["entry"]) / risk, 2)
    return jsonify(data)


@app.post("/api/picks/add")
@login_required
def add_pick():
    """Add a pick from daily numbers; entry/stop/targets are built by plan_levels (ATR based)."""
    import picks_store

    d = request.get_json(silent=True) or {}
    keys = ("symbol", "name", "cap", "close", "hi52", "lo52", "atr", "sma50", "sma200", "sma150", "sma200_prev",
            "mode", "segment", "scrip_code", "pattern", "note", "ipo", "asof")
    try:
        p = picks_store.add_pick(**{k: d[k] for k in keys if k in d})
    except (picks_store.PicksError, TypeError, ValueError) as e:
        return bad(str(e))
    return jsonify(p)


def process_pending(asof=None):
    """Check every queued stock. Needs a logged-in broker. Returns one result dict per stock."""
    import picks_store, plan_levels

    broker = STATE["broker"]
    out = []
    if broker is None:
        return out
    asof = asof or now_ist().strftime("%Y-%m-%d")
    for item in list(picks_store.load().get("pending", [])):
        sym = item["symbol"]
        try:
            code = item.get("scrip_code") or pick_scrip(sym) or broker.scrip_code(sym)
            out.append(picks_store.admit(item, code, broker.history(code, 420), asof))
        except plan_levels.PlanError as e:
            picks_store.mark_pending_error(sym, e)
            out.append({"symbol": sym, "qualified": None, "error": str(e)})
        except Exception as e:
            picks_store.mark_pending_error(sym, e)
            out.append({"symbol": sym, "qualified": None, "error": str(e)[:160]})
    return out


def _auto_setup_loop():
    while True:
        time.sleep(float(os.getenv("AUTO_SETUP_SECS", "30")))
        try:
            import picks_store

            if STATE["broker"] is not None and picks_store.load().get("pending"):
                process_pending()
        except Exception:
            pass


@app.post("/api/picks/queue")
@login_required
def queue_pick():
    """Queue a symbol; it is checked straight away and, if it passes the trend template, added with levels."""
    import picks_store

    d = request.get_json(silent=True) or {}
    try:
        picks_store.queue_stock(d.get("symbol", ""), cap=d.get("cap") or None, mode=d.get("mode") or "Swing",
                                name=d.get("name"), ipo=bool(d.get("ipo")), scrip_code=d.get("scrip_code") or None,
                                fno_auto=bool(d.get("fno_auto")))
    except picks_store.PicksError as e:
        return bad(str(e))
    return jsonify({"results": process_pending()})


@app.post("/api/picks/process")
@login_required
def process_picks():
    return jsonify({"results": process_pending()})


@app.post("/api/picks/refresh")
@login_required
def refresh_picks():
    """Recompute each pick's moving averages, 52w range and ATR from 5paisa daily candles.
    Body: {"symbols": [..] (optional), "replan": false}. Entry/stop/targets change only when replan is true."""
    import picks_store

    d = request.get_json(silent=True) or {}
    want = {str(x).upper() for x in (d.get("symbols") or [])}
    broker, updated, errors = STATE["broker"], [], {}
    live = bool(d.get("live"))
    today = now_ist().strftime("%Y-%m-%d")
    ltps = {}
    if live:  # one feed call for every pick: today's live price becomes the latest daily bar
        try:
            sel = [p for p in picks_store.load()["picks"] if not want or p["symbol"].upper() in want]
            codes = {}
            for p in sel:
                try:
                    codes[p["symbol"]] = int(p.get("scrip_code") or broker.scrip_code(p["symbol"]))
                except Exception as e:
                    errors[p["symbol"]] = "no scrip code: %s" % str(e)[:100]
            feed = broker.quotes(list(codes.values()))
            for sym, c in codes.items():
                q = feed.get(c)
                if q and q.get("ltp"):
                    ltps[sym] = float(q["ltp"])
        except Exception as e:
            return bad("Live price feed failed: %s" % str(e)[:160], 502)
    for p in picks_store.load()["picks"]:
        sym = p["symbol"]
        if want and sym.upper() not in want:
            continue
        try:
            code = p.get("scrip_code") or broker.scrip_code(sym)
            bars = broker.history(code, 420)
            if live:
                px = ltps.get(sym)
                if not px:
                    errors.setdefault(sym, "no live price, left unchanged")
                    continue
                if bars and str(bars[-1]["date"])[:10] == today:  # today's candle already exists: stretch it to the live price
                    b = bars[-1]
                    b["close"], b["high"], b["low"] = px, max(b["high"], px), min(b["low"], px)
                else:
                    bars.append({"date": today, "open": px, "high": px, "low": px, "close": px, "volume": 0.0})
            picks_store.refresh_pick(sym, bars, replan=bool(d.get("replan")), asof=today)
            updated.append(sym)
        except Exception as e:
            errors[sym] = str(e)[:160]
    return jsonify({"updated": updated, "errors": errors})


@app.get("/api/quotes")
@login_required
def quotes():
    """Live prices. ?q=SYM or SYM:scripcode, comma separated (max 50). Used by the Screener, ticket and Portfolio pages."""
    broker = STATE["broker"]
    wanted, errors = [], {}
    for item in (request.args.get("q") or "").split(",")[:50]:
        sym, _, code = item.strip().upper().partition(":")
        if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym) or sym in wanted:
            continue
        if code.isdigit():
            SCRIPS[sym] = int(code)
        wanted.append(sym)
    for sym in wanted:
        if sym not in SCRIPS:
            try:
                SCRIPS[sym] = broker.scrip_code(sym)
            except Exception as e:
                errors[sym] = str(e)[:120]
    codes = {s: SCRIPS[s] for s in wanted if s in SCRIPS}
    try:
        feed = broker.quotes(list(codes.values()))
    except Exception as e:
        return bad("Price feed failed: %s" % e, 502)
    out = {}
    for s, c in codes.items():
        q = feed.get(int(c))
        if q and q.get("ltp"):
            out[s] = q
        else:
            errors.setdefault(s, "no price returned")
    return jsonify({"quotes": out, "errors": errors, "market_open": market_open() or MODE == "MOCK",
                    "time": now_ist().strftime("%H:%M:%S")})


CHART_CACHE = {}  # symbol -> (time, payload); candles change once a day, so five minutes is plenty


def _sma_series(closes, n):
    out, run = [], 0.0
    for i, c in enumerate(closes):
        run += c
        if i >= n:
            run -= closes[i - n]
        out.append(round(run / n, 2) if i >= n - 1 else None)
    return out


@app.get("/api/myip")
def myip():
    """The public IPv4 address this PC sends broker orders from. Register exactly this address in your 5paisa API settings."""
    try:  # same HTTP stack the 5paisa SDK uses, so this shows the address 5paisa will really see
        import httpx  # orders go out through httpx in the 5paisa SDK

        ip = httpx.get("https://api.ipify.org", timeout=8).text.strip()
    except Exception as e:
        return bad("Could not look up the IP: %s" % str(e)[:100], 502)
    return jsonify({"ip": ip, "is_ipv4": ":" not in ip,
                    "ipv4_forced": os.getenv("FORCE_IPV4", "1").strip().lower() not in ("0", "no", "false", "off")})


def _to_window(p, off):
    """Pattern line indexes are into the full candle list; the chart shows only the last `keep` bars."""
    q, lines = dict(p), []
    for x0, y0, x1, y1, lab in p["lines"]:
        if x1 == x0:
            continue
        if x0 < off:  # starts before the visible window: cut the line where the window begins
            y0 += (y1 - y0) * (off - x0) / (x1 - x0)
            x0 = off
        if x1 > x0:
            lines.append([x0 - off, round(y0, 2), x1 - off, round(y1, 2), lab])
    q["lines"] = lines
    return q


@app.get("/api/chart/<symbol>")
@login_required
def chart(symbol):
    """About six months of daily candles for the Desk charts, with 50/150/200-day averages worked out on the full year."""
    sym = str(symbol).upper()
    if sym.startswith("CO_"):  # commodity futures: handled by commodity_auto, equity charts below are unchanged
        import commodity_auto
        try:
            return jsonify(commodity_auto.chart_payload(STATE["broker"], sym))
        except Exception as e:
            return bad("Chart data failed: %s" % str(e)[:120], 502)
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return bad("Bad symbol")
    hit = CHART_CACHE.get(sym)
    if hit and time.time() - hit[0] < 300:
        return jsonify(hit[1])
    broker = STATE["broker"]
    try:
        if sym not in SCRIPS:
            SCRIPS[sym] = pick_scrip(sym) or broker.scrip_code(sym)
        bars = broker.history(SCRIPS[sym], 420)
    except Exception as e:
        return bad("Chart data failed: %s" % str(e)[:120], 502)
    if not bars:
        return bad("No candles returned", 404)
    closes = [b["close"] for b in bars]
    keep = 130  # trading days, about six months
    out = {
        "symbol": sym,
        "bars": [{"d": b["date"], "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"], "v": b["volume"]}
                 for b in bars[-keep:]],
        "ma50": _sma_series(closes, 50)[-keep:],
        "ma150": _sma_series(closes, 150)[-keep:],
        "ma200": _sma_series(closes, 200)[-keep:],
    }
    try:
        import patterns

        found = patterns.detect(bars)
        off = max(0, len(bars) - keep)
        out["patterns"] = [_to_window(p, off) for p in found["patterns"]]
        out["candles"] = found["candles"]
    except Exception:  # a pattern problem must never take the chart down
        out["patterns"], out["candles"] = [], []
    CHART_CACHE[sym] = (time.time(), out)
    return jsonify(out)


@app.get("/api/portfolio")
@login_required
def portfolio():
    b = STATE["broker"]
    out = {}
    for key, fn in (("funds", b.funds), ("holdings", b.holdings), ("positions", b.positions)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key], out.setdefault("errors", {})[key] = [], str(e)
    return jsonify(out)


@app.get("/api/orders")
@login_required
def orders():
    try:
        return jsonify({"orders": STATE["broker"].orders()})
    except Exception as e:
        return bad("Could not read order book: %s" % e, 502)


@app.post("/api/orders/cancel")
@login_required
def cancel_order():
    eid = str((request.get_json(silent=True) or {}).get("exch_order_id", "")).strip()
    if not eid:
        return bad("exch_order_id required")
    if not sends_orders():
        # Safe: nothing is sent to 5paisa in DRY-RUN, the button just reports what it would do.
        return jsonify({"ok": True, "dry_run": True, "message": "DRY-RUN: would cancel order %s. Nothing was sent to 5paisa." % eid})
    resp = STATE["broker"].cancel(eid)
    return jsonify({"ok": resp_ok(resp), "message": resp_msg(resp)})


def submit_trade(p, broker, extra=None):
    """Create the trade, send the entry and start its watcher. Used by the order ticket and by auto-trading."""
    tid = uuid.uuid4().hex[:8]
    t = {
        "id": tid, "tag": "T" + tid[:5], "params": p, "mode": MODE, "status": "NEW",
        "created": now_ist().isoformat(timespec="seconds"), "steps": [],
        "entry_ids": set(), "sl_ids": set(), "scrip": None, "cancel": threading.Event(),
        "kind": "BUY", "trail": ({**p["trail"], "high": p["entry"]} if p.get("trail") else None),
        "xit": (extra or {}).get("exit"), "auto": bool((extra or {}).get("auto")),
    }
    with TLOCK:
        TRADES[tid] = t
    log(t, "%s %s x%d | %s entry %.2f | stop %.2f | risk Rs%.0f" %
        (p["mode"], p["symbol"], p["qty"], p["order_type"], p["entry"], p["stop"], p["risk"]))

    if p.get("trail"):
        log(t, "Trailing stop: %s below the highest price after the entry fills" % trail_text(p["trail"]))
    try:
        t["scrip"] = p["scrip_code"] or pick_scrip(p["symbol"]) or broker.scrip_code(p["symbol"])
    except Exception as e:
        t["status"] = "REJECTED"
        log(t, "Scrip lookup failed: %s" % e, "error")
        return t
    log(t, "Scrip code %s" % t["scrip"])

    if MODE == "LIVE" and not market_open() and os.getenv("ORDERS_OUTSIDE_HOURS", "no").lower() != "yes":
        t["status"] = "REJECTED"
        log(t, "Market is closed (09:15-15:30 IST, weekdays): no order was sent. Set ORDERS_OUTSIDE_HOURS=yes in .env to allow after-hours orders.", "error")
        return t

    intraday = p["mode"] == "Intraday"
    if p["order_type"] == "LIMIT":
        pl = payload("B", t["scrip"], p["qty"], p["entry"], intraday, 0, t["tag"] + "E")
    elif p["order_type"] == "MARKET":
        pl = payload("B", t["scrip"], p["qty"], 0, intraday, 0, t["tag"] + "E")
    else:  # STOP_ENTRY: buy only once price trades up through the trigger
        pl = payload("B", t["scrip"], p["qty"], tick(p["entry"] * (1 + SL_BUFFER_PCT / 100)), intraday, p["entry"], t["tag"] + "E")

    if not sends_orders():
        t["status"] = "DRY_RUN"
        log(t, "DRY-RUN: would send entry %s" % pl, "warn")
        stop_limit = tick(p["stop"] * (1 - SL_BUFFER_PCT / 100))
        log(t, "DRY-RUN: after fill would send stop-loss SELL trigger %.2f limit %.2f" % (p["stop"], stop_limit), "warn")
        if p.get("trail"):
            log(t, "DRY-RUN: after fill the stop would then trail %s below the high" % trail_text(p["trail"]), "warn")
        log(t, "No order was sent. Set LIVE_TRADING=yes in .env to trade for real.", "warn")
        return t

    try:
        resp = broker.place(**pl)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if not resp_ok(resp):
        t["status"] = "REJECTED"
        log(t, "Entry rejected: %s" % resp_msg(resp), "error")
        return t
    t["entry_ids"] = order_ids(resp) | {t["tag"] + "E"}
    t["status"] = "ENTRY_PLACED"
    log(t, "Entry order accepted. Waiting for execution before placing the stop-loss.", "ok")
    threading.Thread(target=watch_entry, args=(t, broker), daemon=True).start()
    return t


@app.post("/api/trade")
@login_required
def trade():
    try:
        p = normalize(request.get_json(silent=True) or {})
    except ValueError as e:
        return bad(str(e))
    if MODE == "LIVE" and LIVE_CONFIRM and p["confirm"] != p["symbol"]:
        return bad("Type the symbol (%s) to confirm a live order" % p["symbol"])

    broker = STATE["broker"]
    return jsonify(view(submit_trade(p, broker)))


# ----------------------------------------------------------------------- stop-loss / trailing stop on shares you already hold
def normalize_exit(body, trailing):
    symbol = str(body.get("symbol", "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", symbol):
        raise ValueError("Invalid symbol")
    mode = body.get("mode")
    if mode not in ("Swing", "Intraday"):
        raise ValueError("Mode must be Swing or Intraday")
    try:
        qty = int(body.get("qty"))
    except (TypeError, ValueError):
        raise ValueError("Enter a whole-number quantity")
    if qty <= 0:
        raise ValueError("Quantity must be positive")
    raw = body.get("trigger")
    trigger = None
    if raw not in (None, ""):
        try:
            trigger = float(raw)
        except (TypeError, ValueError):
            raise ValueError("Check the stop price")
        if trigger <= 0:
            raise ValueError("Stop price must be positive")
    trail = parse_trail(body, trigger)
    if trailing and not trail:
        raise ValueError("Choose how to trail (percent or rupees) and the distance")
    if not trailing and trigger is None:
        raise ValueError("Enter the stop trigger price")
    sc = body.get("scrip_code")
    return {"symbol": symbol, "mode": mode, "qty": qty, "trigger": trigger, "trail": trail,
            "scrip_code": int(sc) if str(sc or "").isdigit() else None,
            "confirm": str(body.get("confirm", "")).strip().upper()}


def held_qty(broker, symbol, mode):
    """Shares you can safely sell: a stop must never be bigger than what you hold (it would open a short)."""
    def low(d):
        return {str(k).lower(): v for k, v in d.items()}

    def num(v):
        try:
            return int(float(v or 0))
        except (TypeError, ValueError):
            return 0

    try:
        holds, poss = broker.holdings(), broker.positions()
    except Exception as e:
        raise ValueError("Could not read holdings/positions: %s" % e)
    h = sum(num(low(x).get("quantity")) for x in holds if str(low(x).get("symbol", "")).upper() == symbol)
    n = sum(num(low(x).get("netqty")) for x in poss if str(low(x).get("scripname", "")).upper() == symbol)
    return max(n, 0) if mode == "Intraday" else (h or max(n, 0))


def exit_order(trailing):
    try:
        p = normalize_exit(request.get_json(silent=True) or {}, trailing)
    except ValueError as e:
        return bad(str(e))
    if MODE == "LIVE" and LIVE_CONFIRM and p["confirm"] != p["symbol"]:
        return bad("Type the symbol (%s) to confirm a live order" % p["symbol"])
    broker = STATE["broker"]
    try:
        have = held_qty(broker, p["symbol"], p["mode"])
    except ValueError as e:
        return bad(str(e), 502)
    if p["qty"] > have:
        return bad("You hold %d of %s (%s). A stop for %d would sell shares you do not have." % (have, p["symbol"], p["mode"], p["qty"]))
    try:
        scrip = p["scrip_code"] or pick_scrip(p["symbol"]) or broker.scrip_code(p["symbol"])
    except Exception as e:
        return bad("Scrip lookup failed: %s. Enter the scrip code manually." % e)
    try:
        ltp = broker.ltp(scrip)
    except Exception:
        ltp = None
    trigger = p["trigger"]
    if trailing and trigger is None:
        if not ltp:
            return bad("Live price unavailable: enter the initial stop price")
        trigger = trail_level(p["trail"], ltp)
    trigger = tick(trigger)
    if ltp and trigger >= ltp:
        return bad("Stop %.2f must be below the current price %.2f" % (trigger, ltp))
    tid = uuid.uuid4().hex[:8]
    t = {
        "id": tid, "tag": "T" + tid[:5], "mode": MODE, "status": "NEW", "created": now_ist().isoformat(timespec="seconds"),
        "steps": [], "entry_ids": set(), "sl_ids": set(), "scrip": scrip, "cancel": threading.Event(),
        "kind": "TRAIL" if trailing else "STOP",
        "trail": ({**p["trail"], "high": ltp or trigger} if trailing else None),
        "params": {"symbol": p["symbol"], "mode": p["mode"], "order_type": "EXIT", "qty": p["qty"], "entry": ltp or 0,
                   "stop": trigger, "capital": 0, "risk": round((ltp - trigger) * p["qty"], 2) if ltp else 0},
    }
    with TLOCK:
        TRADES[tid] = t
    log(t, "%s %s x%d | %s | stop %.2f%s" % (p["mode"], p["symbol"], p["qty"], "Trailing stop" if trailing else "Stop-loss", trigger,
                                           (" | last price %.2f" % ltp) if ltp else ""))
    if trailing:
        log(t, "Trail: %s below the highest price" % trail_text(p["trail"]))
    if not sends_orders():
        log(t, "DRY-RUN: would send stop-loss SELL trigger %.2f limit %.2f. Nothing was sent." % (trigger, sl_limit(trigger)), "warn")
        if trailing:
            t["status"] = "DRY_TRAIL"
            start_trailing(t, broker)
        else:
            t["status"] = "DRY_RUN"
        return jsonify(view(t))
    if place_stop(t, broker, trigger) and trailing:
        start_trailing(t, broker)
    return jsonify(view(t))


@app.post("/api/stop")
@login_required
def set_stop():
    return exit_order(False)


@app.post("/api/trail")
@login_required
def set_trail():
    return exit_order(True)


@app.post("/api/trades/<tid>/cancel")
@login_required
def stop_watch(tid):
    t = TRADES.get(tid)
    if not t:
        return bad("Unknown trade", 404)
    t["cancel"].set()
    return jsonify(view(t))


def view(t):
    with TLOCK:
        return {k: t[k] for k in ("id", "mode", "status", "created", "steps")} | {
            "params": t["params"], "kind": t.get("kind", "BUY"), "trail": dict(t["trail"]) if t.get("trail") else None}


@app.get("/api/trades")
@login_required
def trades():
    with TLOCK:
        return jsonify({"trades": sorted((view(t) for t in TRADES.values()), key=lambda x: x["created"], reverse=True)})


if os.getenv("AUTO_SETUP", "1") == "1":
    threading.Thread(target=_auto_setup_loop, daemon=True, name="auto-setup").start()


# ----------------------------------------------------------------------- BSE F&O bhavcopy
import bse_fo


@app.get("/api/bsefo")
@login_required
def bsefo_summary():
    try:
        return jsonify(bse_fo.summary(request.args.get("date") or None))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except bse_fo.BseFoError as e:
        return bad(str(e), 422)


@app.get("/api/bsefo/chain")
@login_required
def bsefo_chain():
    try:
        return jsonify(bse_fo.chain(request.args.get("symbol", "SENSEX"), request.args.get("expiry") or None,
                                    request.args.get("date") or None))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except bse_fo.BseFoError as e:
        return bad(str(e), 422)


@app.post("/api/bsefo/upload")
@login_required
def bsefo_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return bad("Choose a BhavCopy_BSE_FO csv file.")
    try:
        return jsonify(bse_fo.save_upload(f.filename, f.read(bse_fo.MAX_BYTES + 1)))
    except bse_fo.BseFoError as e:
        return bad(str(e), 422)


# ----------------------------------------------------------------------- archive (old exchange files)
import archive_data


@app.get("/api/archive")
@login_required
def archive_list():
    return jsonify({"files": archive_data.files()})


@app.get("/api/archive/view")
@login_required
def archive_view():
    try:
        return jsonify(archive_data.view(request.args.get("name", ""), request.args.get("q", ""),
                                         request.args.get("sort", "turnover"), request.args.get("limit", 50)))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except archive_data.ArchiveError as e:
        return bad(str(e), 422)


@app.post("/api/archive/upload")
@login_required
def archive_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return bad("Choose an archive csv file.")
    try:
        return jsonify(archive_data.save_upload(f.filename, f.read(archive_data.MAX_BYTES + 1)))
    except archive_data.ArchiveError as e:
        return bad(str(e), 422)
    except bse_fo.BseFoError as e:
        return bad(str(e), 422)


# ----------------------------------------------------------------------- margin and commodity files
import margin_data


def _margin_call(fn, *a, **k):
    try:
        return jsonify(fn(*a, **k))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except margin_data.MarginError as e:
        return bad(str(e), 422)


@app.get("/api/margin")
@login_required
def margin_summary():
    return _margin_call(margin_data.summary)


@app.get("/api/margin/haircuts")
@login_required
def margin_haircuts():
    syms = [x for x in re.split(r"[,\s]+", request.args.get("symbols", "").upper()) if re.fullmatch(r"[A-Z0-9&\-]{1,20}", x)][:200]
    return _margin_call(margin_data.haircuts, syms)


@app.get("/api/margin/lookup")
@login_required
def margin_lookup():
    kind = "mf" if request.args.get("kind") == "mf" else "all"
    return _margin_call(margin_data.lookup, request.args.get("q", ""), kind)


@app.get("/api/margin/commodities")
@login_required
def margin_commodities():
    return _margin_call(margin_data.commodities)


@app.post("/api/margin/upload")
@login_required
def margin_upload():
    fs = [f for f in request.files.getlist("file") if f and f.filename][:20]
    if not fs:
        return bad("Choose one or more margin or commodity files.")
    done, errors = [], []
    for f in fs:
        try:
            done.append(margin_data.save_upload(f.filename, f.read(margin_data.MAX_BYTES + 1)))
        except margin_data.MarginError as e:
            errors.append({"name": f.filename, "error": str(e)})
    return jsonify({"saved": done, "errors": errors}), (200 if done else 422)


# ----------------------------------------------------------------------- NSE commodity bhavcopy
import nse_co


def _nseco_call(fn, *a):
    try:
        return jsonify(fn(*a))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except nse_co.NseCoError as e:
        return bad(str(e), 422)


@app.get("/api/nseco")
@login_required
def nseco_summary():
    return _nseco_call(nse_co.summary, request.args.get("date") or None)


@app.get("/api/nseco/chain")
@login_required
def nseco_chain():
    return _nseco_call(nse_co.chain, request.args.get("symbol", "CRUDEOIL"), request.args.get("expiry") or None, request.args.get("date") or None, request.args.get("ex") or None)


@app.post("/api/nseco/upload")
@login_required
def nseco_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return bad("Choose a BhavCopy_NSE_CO or BhavCopy_BSE_CO csv file.")
    try:
        return jsonify(nse_co.save_upload(f.filename, f.read(nse_co.MAX_BYTES + 1)))
    except nse_co.NseCoError as e:
        return bad(str(e), 422)


# ----------------------------------------------------------------------- SPAN margin (NSE commodity)
import span_margin


def _span_call(fn, *a):
    try:
        return jsonify(fn(*a))
    except FileNotFoundError as e:
        return bad(str(e), 404)
    except span_margin.SpanError as e:
        return bad(str(e), 422)


@app.get("/api/span")
@login_required
def span_info():
    return _span_call(span_margin.commodities)


@app.get("/api/span/contracts")
@login_required
def span_contracts():
    return _span_call(span_margin.contracts, request.args.get("cc", ""))


@app.post("/api/span/calc")
@login_required
def span_calc():
    d = request.get_json(silent=True) or {}
    if not isinstance(d.get("positions"), list):
        return bad("positions must be a list.")
    return _span_call(span_margin.calc, str(d.get("commodity", "")), d["positions"])


@app.post("/api/span/upload")
@login_required
def span_upload():
    fs = [f for f in request.files.getlist("file") if f and f.filename][:12]
    if not fs:
        return bad("Choose one or more nsccl_o...spn files.")
    done, errors = [], []
    for f in fs:
        try:
            done.append(span_margin.save_upload(f.filename, f.read(span_margin.MAX_BYTES + 1)))
        except span_margin.SpanError as e:
            errors.append({"name": f.filename, "error": str(e)})
    return jsonify({"saved": done, "errors": errors}), (200 if done else 422)


# --- Commodity futures: trend read, levels, charts, dry-run signals (nothing is ever sent) ---
@app.get("/api/commodity")
@login_required
def commodity_scan():
    import commodity_auto

    if STATE["broker"] is None:
        return bad("Log in to 5paisa first: commodity candles come from the broker.", 401)
    try:
        return jsonify(commodity_auto.scan(STATE["broker"], _auto_capital(), MAX_RISK_PCT, force=request.args.get("refresh") == "1"))
    except Exception as e:
        return bad("Commodity scan failed: %s" % str(e)[:160], 500)


FUT_MAX_LOTS = int(os.getenv("FUT_MAX_LOTS", "1"))  # hard cap per click, whatever the page sends


@app.post("/api/fut/order")
@login_required
def fut_order():
    """One-click Buy / Sell of a futures contract (F&O stock future or NSE commodity future): a single LIMIT order
    just through the live price, lots x lot size. NO stop-loss is placed for you. Dry-run unless LIVE_TRADING=yes."""
    import datetime as _dt
    import span_margin, commodity_auto

    d = request.get_json(silent=True) or {}
    market = str(d.get("market", "")).lower()
    side = "B" if str(d.get("side", "")).upper().startswith("B") else "S" if str(d.get("side", "")).upper().startswith("S") else None
    sym = _sym(d)
    try:
        lots = int(d.get("lots", 1))
    except (TypeError, ValueError):
        return bad("Lots must be a whole number")
    if market not in ("fno", "commodity") or not side or not sym:
        return bad("Need market (fno or commodity), side (buy or sell) and a symbol")
    if not 1 <= lots <= FUT_MAX_LOTS:
        return bad("Lots must be between 1 and %d (FUT_MAX_LOTS in .env)" % FUT_MAX_LOTS)
    broker = STATE["broker"]
    exch, etype = ("N", "D") if market == "fno" else (commodity_auto.EXCH, commodity_auto.ETYPE)
    try:
        cc = span_margin.load()["cc"].get(sym)
        if not cc:
            return bad("No SPAN data for %s, so the lot size is unknown. Upload today's SPAN file first." % sym)
        lot_size = cc["cvf"]
        expiry = str(d.get("expiry") or "")
        if not expiry:
            today = _dt.date.today()
            exps = [e for e in span_margin.contracts(sym)["futures"] if (_dt.date.fromisoformat(e) - today).days >= 3]
            if not exps:
                return bad("No usable futures expiry found for %s" % sym)
            expiry = exps[0]
        code = broker.fut_scrip(exch, etype, sym, expiry)
        if not code:
            return bad("%s %s is not in the 5paisa scrip master (%s/%s)" % (sym, expiry, exch, etype))
        q = broker.quotes([int(code)], exch=exch, etype=etype).get(int(code))
    except Exception as e:
        return bad("Could not prepare the order: %s" % str(e)[:160], 502)
    if not q or not q.get("ltp"):
        return bad("No live price for %s %s" % (sym, expiry), 502)
    t = 0.05 if market == "fno" else commodity_auto._tick(q["ltp"])
    price = round(round(q["ltp"] * (1.003 if side == "B" else 0.997) / t) * t, 2)
    qty = int(round(lots * lot_size))
    pl = payload(side, code, qty, price, bool(d.get("intraday")), 0, "F" + uuid.uuid4().hex[:6])
    pl["Exchange"], pl["ExchangeType"] = exch, etype
    info = {"market": market, "symbol": sym, "expiry": expiry, "side": "BUY" if side == "B" else "SELL", "lots": lots,
            "lot_size": lot_size, "qty": qty, "limit": price, "ltp": q["ltp"], "mode": MODE}
    rec = {**info, "time": now_ist().isoformat(timespec="seconds")}
    if not sends_orders():
        rec["result"] = "DRY-RUN: nothing sent"
        _fut_log(rec)
        return jsonify({**info, "sent": False, "message": "DRY-RUN: would send %s. Set LIVE_TRADING=yes to trade for real." % pl})
    try:
        resp = broker.place(**pl)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    rec["result"] = "accepted" if resp_ok(resp) else "rejected: " + resp_msg(resp)
    _fut_log(rec)
    if not resp_ok(resp):
        return bad("Order rejected: %s" % resp_msg(resp), 502)
    if side != "B":
        return jsonify({**info, "sent": True, "protected": False, "message": "Order accepted. Short positions get no automatic stop or trail: set a buy-stop yourself in 5paisa."})
    try:
        tr = _protect_future(pl, resp, info, code, exch, etype, d, broker)
        return jsonify({**info, "sent": True, "protected": True, "stop": tr["params"]["stop"], "trail": tr["trail"],
                        "message": "Order accepted. Once it fills, a stop-loss at %.2f is placed and trails %s below the high." % (tr["params"]["stop"], trail_text(tr["trail"]))})
    except Exception as e:
        return jsonify({**info, "sent": True, "protected": False, "message": "Order accepted but the stop/trail could not be set up (%s). Set a stop yourself in 5paisa NOW." % str(e)[:120]})


FUT_STOP_PCT = float(os.getenv("FUT_STOP_PCT", "2"))
FUT_TRAIL_PCT = float(os.getenv("FUT_TRAIL_PCT", "1.5"))


def _tp_loop(trade, broker):
    """Fixed take profit: once the entry is filled and the stop is on, sell everything when the price reaches entry x (1 + tp%)."""
    entry = float(trade["params"]["entry"])
    target = tick(entry * (1 + float(trade["tp_pct"]) / 100))
    deadline = time.time() + WATCH_TIMEOUT
    while time.time() < deadline and not trade["cancel"].is_set():
        if trade.get("closed") or trade["status"] not in ("ACTIVE_WITH_STOP", "TRAILING"):
            return
        try:
            q = broker.quotes([int(trade["scrip"])], exch=trade["exch"], etype=trade["etype"]).get(int(trade["scrip"]))
            ltp = float(q["ltp"]) if q else None
        except Exception:
            ltp = None
        if ltp and ltp >= target:
            with trade.setdefault("xlock", threading.RLock()):
                if trade.get("closed"):
                    return
                if exit_everything(trade, broker, "TARGET", "Take profit %.2f%% reached at %.2f" % (float(trade["tp_pct"]), ltp)):
                    return
        trade["cancel"].wait(3)


def _protect_future(pl, resp, info, code, exch, etype, d, broker):
    """After a live futures BUY is accepted: watch the fill, then place a stop-loss at the broker and trail it up."""
    entry = float(info["limit"])
    stop = tick(float(d["stop"])) if d.get("stop") else tick(entry * (1 - FUT_STOP_PCT / 100))
    if "trail_pct" in d and not d["trail_pct"]:
        trail = None  # fixed stop and take profit only
    else:
        trail = parse_trail({"trail_type": "PCT", "trail": float(d.get("trail_pct") or FUT_TRAIL_PCT)}, entry)
    if stop >= entry:
        raise ValueError("stop must be below entry")
    tid = uuid.uuid4().hex[:8]
    p = {"symbol": "%s %s" % (info["symbol"], info["expiry"]), "mode": "Intraday" if d.get("intraday") else "Swing", "order_type": "LIMIT",
         "qty": info["qty"], "entry": entry, "stop": stop, "capital": 0, "scrip_code": int(code), "confirm": "",
         "risk": round((entry - stop) * info["qty"], 2), "trail": trail}
    t = {"id": tid, "tag": "T" + tid[:5], "params": p, "mode": MODE, "status": "ENTRY_PLACED",
         "created": now_ist().isoformat(timespec="seconds"), "steps": [], "entry_ids": order_ids(resp) | {pl["RemoteOrderID"]},
         "sl_ids": set(), "scrip": int(code), "exch": exch, "etype": etype, "cancel": threading.Event(), "kind": "BUY",
         "trail": ({**trail, "high": entry} if trail else None), "xit": None, "auto": False,
         "tp_pct": float(d["tp_pct"]) if d.get("tp_pct") else None}
    with TLOCK:
        TRADES[tid] = t
    log(t, "Futures BUY %s x%d accepted. Stop %.2f (%.2f%% below), %s once filled." % (
        p["symbol"], p["qty"], stop, (entry - stop) / entry * 100,
        ("trailing " + trail_text(trail)) if trail else ("take profit %.2f%% (%.2f)" % (float(d.get("tp_pct") or 0), entry * (1 + float(d.get("tp_pct") or 0) / 100)))), "ok")
    threading.Thread(target=watch_entry, args=(t, broker), daemon=True).start()
    return t


def _fut_log(rec):
    import json
    try:
        import journal
        journal.from_signal("futures one-click", rec)
    except Exception:
        pass

    path = Path(__file__).with_name("fut_orders_log.json")
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = []
    try:
        path.write_text(json.dumps((rows + [rec])[-300:]), encoding="utf-8")
    except OSError:
        pass


@app.get("/api/journal/status")
@login_required
def journal_status():
    import journal

    return jsonify(journal.status())


# ----------------------------------------------------------------------- F&O stock options: ATM / ITM / OTM and one-lot buy
import options_atm
import options_auto

OPT_STOP_PCT = float(os.getenv("OPT_STOP_PCT", "0.5"))   # stop-loss, % below the entry premium
OPT_TP_PCT = float(os.getenv("OPT_TP_PCT", "2"))        # take profit, % above the entry premium
OPT_TRAIL_PCT = float(os.getenv("OPT_TRAIL_PCT", "0"))  # 0 = no trailing stop (fixed stop and take profit)
OPT_MIN_DAYS = int(os.getenv("OPT_MIN_DAYS", "3"))


def _opt_plan(broker, sym, exch, cp, expiry):
    sym, exch, cp = sym.upper(), (exch or "N").upper(), (cp or "CE").upper()
    if exch not in ("N", "B") or cp not in ("CE", "PE") or not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        raise ValueError("Symbol, exchange (N or B) or CE/PE is not valid")
    contracts = broker.option_contracts(exch, sym)
    if not contracts:
        raise LookupError("%s has no listed options on %s" % (sym, "NSE" if exch == "N" else "BSE"))
    spot = broker.spot(exch, sym)
    expiry = expiry or options_atm.pick_expiry(contracts, min_days=OPT_MIN_DAYS) or options_atm.pick_expiry(contracts, min_days=0)
    return options_atm.plan(contracts, spot, expiry, cp), sym, exch, cp


def _opt_execute(broker, sym, exch, cp, expiry, level, lots=1, auto=False, dry=None):
    """Price the chosen strike and buy `lots` lots (one limit order just through the premium). Long options only."""
    plan, sym, exch, cp = _opt_plan(broker, sym, exch, cp, expiry)
    lv = next((l for l in plan["levels"] if l["label"] == str(level).upper()), None)
    if not lv:
        raise LookupError("%s is not on the strike ladder for %s" % (level, sym))
    if not lv.get("lot"):
        raise LookupError("Lot size unknown for %s: check the scrip master" % sym)
    q = broker.quotes([lv["scrip"]], exch=exch, etype="D").get(int(lv["scrip"]))
    if not q or not q.get("ltp"):
        raise LookupError("No live premium for %s %s %s" % (sym, lv["strike"], cp))
    ltp = float(q["ltp"])
    limit = round(round(ltp * 1.01 / 0.05) * 0.05, 2)
    lots = max(1, int(lots))
    qty = lots * int(lv["lot"])
    cost = round(qty * limit, 2)
    stop = min(tick(limit * (1 - OPT_STOP_PCT / 100)), round(limit - 0.05, 2))  # always at least one tick below the entry
    tp = tick(limit * (1 + OPT_TP_PCT / 100)) if OPT_TP_PCT else None
    risk = round((limit - stop) * qty, 2)
    if cost > MAX_ORDER_VALUE:
        raise ValueError("Order value Rs%.0f exceeds MAX_ORDER_VALUE Rs%.0f" % (cost, MAX_ORDER_VALUE))
    try:
        cap = _auto_capital()
    except Exception:
        cap = None
    if cap and risk / cap * 100 > MAX_RISK_PCT + 1e-9:
        raise ValueError("Premium risk Rs%.0f is %.2f%% of capital, over MAX_RISK_PCT %.2f%%" % (risk, risk / cap * 100, MAX_RISK_PCT))
    contract = "%s %s %g %s (%s)" % (sym, plan["expiry"], lv["strike"], cp, "NSE" if exch == "N" else "BSE")
    info = {"contract": contract, "symbol": "%s %g %s" % (sym, lv["strike"], cp), "expiry": plan["expiry"], "exch": exch, "level": lv["label"],
            "strike": lv["strike"], "spot": plan["spot"], "premium": ltp, "limit": limit, "lots": lots, "lot_size": lv["lot"], "qty": qty,
            "cost": cost, "stop": stop, "tp": tp, "risk": risk, "mode": MODE}
    if dry is None:
        dry = not sends_orders()
    if dry or not sends_orders():
        info.update(sent=False, message="DRY-RUN: would BUY %d lot (%d) %s at limit %.2f (cost Rs%.0f), stop %.2f. Spot %.2f is %s, %s." % (
            lots, qty, contract, limit, cost, stop, plan["spot"], lv["label"], "nothing sent"))
        if tp:
            info["message"] = info["message"].replace("Spot", "Take profit %.2f. Spot" % tp, 1)
        _fut_log({**info, "time": now_ist().isoformat(timespec="seconds"), "result": "DRY-RUN: nothing sent"})
        return info
    pl = payload("B", lv["scrip"], qty, limit, False, 0, "O" + uuid.uuid4().hex[:6])
    pl["Exchange"], pl["ExchangeType"] = exch, "D"
    try:
        resp = broker.place(**pl)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    rec = {**info, "time": now_ist().isoformat(timespec="seconds"), "result": "accepted" if resp_ok(resp) else "rejected: " + resp_msg(resp)}
    _fut_log(rec)
    if not resp_ok(resp):
        raise RuntimeError("Order rejected: %s" % resp_msg(resp))
    try:
        tr = _protect_future(pl, resp, {**info, "limit": limit}, lv["scrip"], exch, "D", {"stop": stop, "trail_pct": OPT_TRAIL_PCT, "tp_pct": OPT_TP_PCT}, broker)
        info.update(sent=True, protected=True, message="Order accepted. After the fill: stop-loss %.2f (%.2f%% below)%s%s." % (
            stop, OPT_STOP_PCT, (", take profit %.2f (%.2f%% above)" % (tp, OPT_TP_PCT)) if tp else "",
            (", trailing " + trail_text(tr["trail"])) if tr.get("trail") else ""))
    except Exception as e:
        info.update(sent=True, protected=False, message="Order accepted but the stop/trail failed (%s). Set a stop yourself in 5paisa NOW." % str(e)[:100])
    return info


options_auto.EXEC = lambda broker, sym, exch, cp, expiry, level, lots, auto, dry=None: _opt_execute(broker, sym, exch, cp, expiry, level, lots, auto, dry)


@app.get("/api/options/atm")
@login_required
def options_atm_view():
    broker = STATE["broker"]
    try:
        plan, sym, exch, cp = _opt_plan(broker, request.args.get("symbol", ""), request.args.get("exch"), request.args.get("cp"), request.args.get("expiry") or None)
        qs = broker.quotes([l["scrip"] for l in plan["levels"]], exch=exch, etype="D") if plan["levels"] else {}
    except (ValueError, LookupError) as e:
        return bad(str(e), 404)
    except Exception as e:
        return bad("Could not read options: %s" % str(e)[:140], 502)
    diag = getattr(broker, "last_feed", None)
    for l in plan["levels"]:
        p = (qs.get(int(l["scrip"])) or {}).get("ltp")
        if p is None:  # the batch call can drop a row: ask for this strike on its own
            try:
                p = (broker.quotes([l["scrip"]], exch=exch, etype="D").get(int(l["scrip"])) or {}).get("ltp")
            except Exception:
                p = None
        if p is None:
            try:  # last resort: the contract's last traded price from the day's history
                bars = broker.intraday(l["scrip"], "5m", 3, exch, "D")
                p = bars[-1]["close"] if bars else None
                l["premium_note"] = "last traded (delayed)" if p else None
            except Exception:
                p = None
        l["premium"] = p
        l["cost_per_lot"] = round(p * l["lot"], 2) if p and l.get("lot") else None
    missing = [l for l in plan["levels"] if l["premium"] is None]
    note = None
    if missing:
        note = "5paisa returned no premium for %d of %d strikes (scrips %s). Feed answer: %s" % (
            len(missing), len(plan["levels"]), ", ".join(str(l["scrip"]) for l in missing[:5]), diag or "no detail")
    if note and exch == "B" and len(missing) == len(plan["levels"]):
        note = ("No trades in %s options on BSE (BSE stock options are listed but almost never traded, so 5paisa has no price). "
                "Switch to NSE for a live premium. [%s]" % (sym, note))
    return jsonify({**plan, "symbol": sym, "exch": exch, "mode": MODE, "auto": options_auto.mode(), "premium_note": note})


@app.post("/api/options/order")
@login_required
def options_order():
    d = request.get_json(silent=True) or {}
    try:
        return jsonify(_opt_execute(STATE["broker"], str(d.get("symbol", "")), d.get("exch"), d.get("cp"), d.get("expiry") or None,
                                    str(d.get("level") or "ATM"), int(d.get("lots") or 1), False))
    except (ValueError, LookupError) as e:
        return bad(str(e))
    except Exception as e:
        return bad(str(e)[:200], 502)


@app.post("/api/options/paste")
@login_required
def options_paste():
    d = request.get_json(silent=True) or {}
    try:
        lot = int(d["lot"]) if d.get("lot") else None
        spot = float(d["spot"]) if d.get("spot") else None
        return jsonify(options_atm.ladder_from_chain(str(d.get("text", ""))[:200000], lot, spot))
    except (ValueError, KeyError) as e:
        return bad(str(e))


# ----------------------------------------------------------------------- watchlist + 1m/5m/15m chart + chart buy/sell
import watchlist

TF_CFG = {"1m": (3, 160), "5m": (6, 150), "15m": (12, 130)}  # interval -> (days to fetch, bars shown)


def _wl_scrip(broker, sym, exch):
    if exch == "N":
        if sym not in SCRIPS:
            SCRIPS[sym] = pick_scrip(sym) or broker.scrip_code(sym)
        return SCRIPS[sym]
    return broker.cash_scrip(exch, sym)


@app.get("/api/watchlist")
@login_required
def watchlist_view():
    broker = STATE["broker"]
    items = watchlist.load()
    for it in items:
        it["ltp"] = it["chg"] = None
        try:
            code = _wl_scrip(broker, it["symbol"], it["exch"])
            q = broker.quotes([code], exch=it["exch"], etype="C").get(int(code))
            if q and q.get("ltp"):
                it["ltp"] = q["ltp"]
                if q.get("prev_close"):
                    it["chg"] = round((q["ltp"] / q["prev_close"] - 1) * 100, 2)
        except Exception as e:
            it["error"] = str(e)[:80]
    return jsonify({"items": items})


@app.post("/api/watchlist")
@login_required
def watchlist_edit():
    d = request.get_json(silent=True) or {}
    try:
        if d.get("remove"):
            return jsonify({"items": watchlist.remove(d.get("symbol", ""), d.get("exch", "N"))})
        return jsonify({"items": watchlist.add(d.get("symbol", ""), d.get("exch", "N"))})
    except ValueError as e:
        return bad(str(e))


@app.get("/api/chart_tf")
@login_required
def chart_tf():
    """Candles for one symbol at 1m, 5m or 15m with session VWAP and EMA10. Read only."""
    sym, exch, tf = request.args.get("symbol", "").upper(), (request.args.get("exch") or "N").upper(), request.args.get("tf", "5m")
    if tf not in TF_CFG or exch not in ("N", "B") or not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return bad("Symbol, exchange or timeframe is not valid")
    days, show = TF_CFG[tf]
    broker = STATE["broker"]
    try:
        code = _wl_scrip(broker, sym, exch)
        bars = broker.intraday(code, tf, days, exch, "C")
    except Exception as e:
        return bad("Could not read %s candles: %s" % (tf, str(e)[:140]), 502)
    if not bars:
        return bad("No %s candles for %s" % (tf, sym), 404)
    k, e10, e20, pv, vv, day = 2.0 / 11, None, None, 0.0, 0.0, None
    out = []
    for b in bars:
        c = float(b["close"])
        e10 = c if e10 is None else c * k + e10 * (1 - k)
        e20 = c if e20 is None else c * (2.0 / 21) + e20 * (1 - 2.0 / 21)
        d = str(b["date"])[:10]
        if d != day:
            day, pv, vv = d, 0.0, 0.0
        pv += (b["high"] + b["low"] + c) / 3 * (b.get("volume") or 0)
        vv += b.get("volume") or 0
        out.append({"t": str(b["date"]), "o": b["open"], "h": b["high"], "l": b["low"], "c": c, "v": b.get("volume") or 0,
                    "vwap": round(pv / vv, 2) if vv else None, "ema10": round(e10, 2), "ema20": round(e20, 2)})
    pats = []
    try:
        import patterns as _pt
        off = len(out) - len(out[-show:])
        pats = [_to_window(q, off) for q in _pt.detect_intraday(bars, lines=True)]
    except Exception:  # a pattern problem must never take the chart down
        pats = []
    return jsonify({"symbol": sym, "exch": exch, "tf": tf, "bars": out[-show:], "mode": MODE, "can_trade": exch == "N", "patterns": pats})


@app.post("/api/chart/buy")
@login_required
def chart_buy():
    """Chart Buy: intraday LIMIT just above the live price, sized from MAX_RISK_PCT, stop under the recent bars' low. NSE only."""
    d = request.get_json(silent=True) or {}
    sym = str(d.get("symbol", "")).upper()
    tf = d.get("tf", "5m") if d.get("tf") in TF_CFG else "5m"
    if (d.get("exch") or "N").upper() != "N" or not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return bad("Chart orders go to NSE cash only")
    broker = STATE["broker"]
    try:
        scrip = _wl_scrip(broker, sym, "N")
        ltp = broker.ltp(scrip)
        bars = broker.intraday(scrip, tf, 2, "N", "C")
        cap = _auto_capital()
    except Exception as e:
        return bad("Could not read the price or margin: %s" % str(e)[:140], 502)
    if not ltp or not bars or not cap:
        return bad("No live price, candles or margin for %s" % sym, 502)
    stop = tick(min(b["low"] for b in bars[-10:]) * 0.999)
    limit = tick(ltp * 1.002)
    if stop >= limit:
        return bad("The recent low %.2f is not below the price %.2f" % (stop, limit))
    qty = autotrade.size(cap, MAX_RISK_PCT, limit, stop, MAX_ORDER_VALUE)
    if qty < 1:
        return bad("Your risk limit leaves no whole share at %.2f with the stop at %.2f" % (limit, stop))
    try:
        p = normalize({"symbol": sym, "mode": "Intraday", "order_type": "LIMIT", "qty": qty, "entry": limit, "stop": stop, "capital": cap, "scrip_code": scrip})
    except ValueError as e:
        return bad(str(e))
    t = submit_trade(p, broker)
    return jsonify({"ok": t["status"] not in ("REJECTED",), "status": t["status"], "qty": qty, "limit": limit, "stop": stop,
                    "message": t["steps"][-1]["msg"] if t["steps"] else ""})


@app.get("/api/options/symbols")
@login_required
def options_symbols():
    import fno_scan
    return jsonify({"symbols": fno_scan.load_fno()})


@app.post("/api/options/sell")
@login_required
def options_sell():
    """Sell-to-close only: sells option lots you already hold (stop and trail cancelled first). It never opens a short option."""
    d = request.get_json(silent=True) or {}
    broker = STATE["broker"]
    try:
        plan, sym, exch, cp = _opt_plan(broker, str(d.get("symbol", "")), d.get("exch"), d.get("cp"), d.get("expiry") or None)
        lv = next((l for l in plan["levels"] if l["label"] == str(d.get("level") or "ATM").upper()), None)
        if not lv:
            return bad("That strike is not on the ladder")
    except (ValueError, LookupError) as e:
        return bad(str(e))
    except Exception as e:
        return bad("Could not read options: %s" % str(e)[:140], 502)
    scrip = int(lv["scrip"])
    name = "%s %g %s" % (sym, lv["strike"], cp)
    with TLOCK:
        mine = [t for t in TRADES.values() if t.get("scrip") == scrip and t.get("kind", "BUY") == "BUY"
                and t["status"] in ("ENTRY_PLACED", "ACTIVE_WITH_STOP", "TRAILING")]
    msgs = []
    for t in mine:
        if t["status"] == "ENTRY_PLACED":
            t["cancel"].set()
            try:
                o = find_order(broker.orders(), t["entry_ids"])
                eid = exch_id(o)
                if eid and sends_orders():
                    broker.cancel(eid)
                t["status"] = "CANCELLED"
                log(t, "Entry order cancelled by your Sell button", "warn")
                msgs.append("Cancelled the pending entry")
            except Exception as e:
                return bad("Could not cancel the pending entry: %s" % e, 502)
        else:
            with t.setdefault("xlock", threading.RLock()):
                if not sends_orders():
                    msgs.append("DRY-RUN: would cancel the stop and sell %d at market" % t["params"]["qty"])
                    continue
                if not exit_everything(t, broker, "SOLD_MANUAL", "Manual sell"):
                    return bad("Could not exit %s: %s" % (name, t["steps"][-1]["msg"]), 502)
                msgs.append("Stop cancelled and %d sold" % t["params"]["qty"])
    if mine:
        return jsonify({"ok": True, "message": "; ".join(msgs)})
    try:
        have = 0
        for x in broker.positions():
            low = {str(k).lower(): v for k, v in x.items()}
            if int(float(low.get("scripcode") or 0)) == scrip:
                have += int(float(low.get("netqty") or 0))
    except Exception as e:
        return bad("Could not read your positions: %s" % str(e)[:120], 502)
    if have < 1:
        return bad("You hold no %s. Selling to open a new option is not offered here." % name)
    qty = min(have, max(1, int(d.get("lots") or 1)) * int(lv["lot"]))
    try:
        q = broker.quotes([scrip], exch=exch, etype="D").get(scrip)
        ltp = float(q["ltp"])
    except Exception:
        return bad("No live premium for %s" % name, 502)
    limit = round(round(ltp * 0.99 / 0.05) * 0.05, 2)
    if not sends_orders():
        return jsonify({"ok": True, "message": "DRY-RUN: would SELL %d of %s at limit %.2f. Nothing was sent." % (qty, name, limit)})
    pl = payload("S", scrip, qty, limit, False, 0, "O" + uuid.uuid4().hex[:6])
    pl["Exchange"], pl["ExchangeType"] = exch, "D"
    try:
        resp = broker.place(**pl)
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if not resp_ok(resp):
        return bad("Sell rejected: %s" % resp_msg(resp), 502)
    return jsonify({"ok": True, "message": "Sold %d of %s at limit %.2f" % (qty, name, limit)})


@app.get("/api/options/log")
@login_required
def options_log():
    return jsonify({"mode": options_auto.mode(), "exch": os.getenv("OPT_EXCH", "N"), "money": os.getenv("OPT_MONEY", "ATM"), "log": options_auto.read_log()[-100:][::-1]})


@app.get("/api/fnoauto/log")
@login_required
def fno_auto_log():
    import fno_auto

    return jsonify({"mode": fno_auto.mode(), "log": fno_auto.read_log()[-100:][::-1]})


@app.get("/api/commodity/log")
@login_required
def commodity_log():
    import commodity_auto

    return jsonify({"mode": commodity_auto.mode(), "log": commodity_auto.read_log()[-100:][::-1]})


# --- Intraday scan (read only): VWAP, opening range, relative volume ---
INTRA_CACHE = {}  # symbol -> (time, result); 5-minute candles only change every few minutes


def _intra_ttl():
    """Per-symbol intraday cache lifetime: short in market hours, long when closed."""
    try:
        base = max(5, int(os.getenv("INTRA_TTL", "5")))
    except ValueError:
        base = 5
    n = now_ist()
    open_ = n.weekday() < 5 and dt.time(9, 15) <= n.time() <= dt.time(15, 35)
    return base if open_ else max(base, 300)


@app.get("/api/intraday")
@login_required
def intraday_scan():
    """Intraday read of the F&O scan leaders plus your picks. ?symbols=A,B limits it. Never places orders."""
    import intraday

    broker = STATE["broker"]
    raw = [x for x in re.split(r"[,\s]+", request.args.get("symbols", "").upper()) if x]
    daily = {}
    try:
        import fno_scan

        sc = fno_scan.scan()
        daily = {r["symbol"]: r for r in sc["fno_pass"]}
        order = [r["symbol"] for r in sc["fno_pass"][:20]]
    except Exception:
        order = []
    if not raw and request.args.get("list") == "fno":
        # F&O view: every F&O stock that passes the daily Minervini scan (up to 30), merged with its intraday read
        raw = list(daily.keys())[:30]
    if not raw and os.getenv("INTRA_LIST", "buckets") == "buckets":
        # Standing requirement: 2 stocks each in Large, Mid, Small, Micro and Nano cap, plus 2 new IPOs (12 stocks)
        try:
            ps = picks_store.load()["picks"]
            srank = {"Triggered": 0, "Watch": 1}
            key = lambda p: (srank.get(p.get("status"), 2), -((p.get("rs_rating") or {}).get("value") or 0))
            chosen = []
            for cap in ("Large", "Mid", "Small", "Micro", "Nano"):
                chosen += [p["symbol"] for p in sorted((p for p in ps if p.get("cap") == cap and not p.get("ipo")), key=key)[:2]]
            chosen += [p["symbol"] for p in sorted((p for p in ps if p.get("ipo")), key=key)[:2]]
            raw = list(dict.fromkeys(chosen))
        except Exception:
            raw = []
    if not raw:
        try:
            order += [p["symbol"] for p in picks_store.load()["picks"]]
        except Exception:
            pass
        try:
            import watchlist as _wl
            order += [i["symbol"] for i in _wl.load() if i["exch"] == "N"]
        except Exception:
            pass
        raw = list(dict.fromkeys(order))
    raw = [x for x in dict.fromkeys(raw) if re.fullmatch(r"[A-Z0-9&\-]{1,20}", x)][:30]
    today = now_ist().date().isoformat()
    rows, errors = [], {}
    for sym in raw:
        hit = INTRA_CACHE.get(sym)
        if hit and time.time() - hit[0] < _intra_ttl():
            res = hit[1]
        else:
            try:
                if sym not in SCRIPS:
                    SCRIPS[sym] = pick_scrip(sym) or broker.scrip_code(sym)
                bars5 = broker.intraday(SCRIPS[sym], "5m", 6)
                res = intraday.analyze(bars5, 5, 15, today)
                if res:
                    try:
                        import patterns as _pt
                        res["pat5"] = _pt.detect_intraday(bars5)
                    except Exception:
                        res["pat5"] = []
            except Exception as e:
                errors[sym] = str(e)[:100]
                continue
            INTRA_CACHE[sym] = (time.time(), res)
        if not res:
            errors[sym] = "No intraday candles"
            continue
        d = daily.get(sym)
        res = _swing_quality(res, _swing_market()["rs"].get(sym, d["rs"] if d else None))
        rows.append({"symbol": sym, "daily_pass": bool(d), "rs": d["rs"] if d else None, "ex": d.get("ex") if d else None, **res})
    rank = {"Long": 0, "Watch": 1, "Wait": 2, "Avoid": 3}
    rows.sort(key=lambda r: (rank.get(r.get("signal"), 4) if r.get("short_signal") != "Short" else 0.5, not r["daily_pass"], -(r.get("rs") or 0)))
    return jsonify({"asof": now_ist().isoformat(timespec="seconds"), "mode": MODE, "rows": rows, "errors": errors})


# --- Swing scan (read only): daily candles, 10/20 EMA, 50-day average, 20-day range, volume pace ---
SWING_CACHE = {}  # symbol -> (time, result)


def _swing_symbols(raw, daily):
    if not raw and request.args.get("list") == "fno":
        raw = list(daily.keys())[:30]
    if not raw and os.getenv("INTRA_LIST", "buckets") == "buckets":
        try:
            ps = picks_store.load()["picks"]
            srank = {"Triggered": 0, "Watch": 1}
            key = lambda p: (srank.get(p.get("status"), 2), -((p.get("rs_rating") or {}).get("value") or 0))
            chosen = []
            for cap in ("Large", "Mid", "Small", "Micro", "Nano"):
                chosen += [p["symbol"] for p in sorted((p for p in ps if p.get("cap") == cap and not p.get("ipo")), key=key)[:2]]
            chosen += [p["symbol"] for p in sorted((p for p in ps if p.get("ipo")), key=key)[:2]]
            raw = list(dict.fromkeys(chosen))
        except Exception:
            raw = []
    if not raw:
        order = list(daily.keys())[:20]
        try:
            order += [p["symbol"] for p in picks_store.load()["picks"]]
        except Exception:
            pass
        raw = list(dict.fromkeys(order))
    return [x for x in dict.fromkeys(raw) if re.fullmatch(r"[A-Z0-9&\-]{1,20}", x)][:30]


def _vol_frac(last_date):
    """Share of a normal day's volume to expect so far, when the newest daily candle is today's unfinished one."""
    n = now_ist()
    if str(last_date)[:10] != n.date().isoformat() or n.weekday() >= 5:
        return 1.0
    mins = (n.hour * 60 + n.minute) - (9 * 60 + 15)
    return 1.0 if mins >= 375 else max(0.1, mins / 375.0)


# --- Swing entry quality: relative strength, market breadth, close near the day's high (tested on 934 stocks; see README) ---
_QUALITY = {"t": 0, "v": None}


def _swing_market():
    """Share of liquid NSE stocks closing above their 50-day average, and the RS rating of every liquid stock. Cached 10 minutes."""
    if _QUALITY["v"] and time.time() - _QUALITY["t"] < 600:
        return _QUALITY["v"]
    out = {"breadth": None, "universe": 0, "rs": {}}
    try:
        import scanner

        c = scanner.cfg()
        ds = scanner.load_dataset()
        latest = len(ds["dates"]) - 1
        act = {s: x for s, x in ds["sym"].items() if x["i"][-1] == latest and len(x["c"]) >= 60
               and sum(x["t"][-20:]) / min(20, len(x["t"])) >= c["rs_min_turnover"]}
        above = sum(1 for x in act.values() if x["c"][-1] > sum(x["c"][-50:]) / 50)
        rets = {s: scanner.returns(x["c"]) for s, x in act.items() if len(x["c"]) > 63}
        out = {"breadth": round(100.0 * above / len(act), 1) if act else None, "universe": len(act),
               "rs": {k: v["value"] for k, v in scanner.rs_ratings(rets).items()}}
    except Exception:
        pass
    _QUALITY.update(t=time.time(), v=out)
    return out


def _swing_quality(res, rs):
    """Adds the three entry-quality checks to a swing row. Gate (SWING_QUALITY_GATE=on) turns a failing Long into Watch."""
    mk = _swing_market()
    min_rs, min_br, min_pos = float(os.getenv("SWING_MIN_RS", "80")), float(os.getenv("SWING_MIN_BREADTH", "50")), float(os.getenv("SWING_MIN_CLOSE_POS", "0.75"))
    fails = []
    if rs is None or rs < min_rs:
        fails.append("RS %s below %g" % (rs if rs is not None else "n/a", min_rs))
    if mk["breadth"] is None or mk["breadth"] < min_br:
        fails.append("market breadth %s%% below %g%%" % (mk["breadth"] if mk["breadth"] is not None else "n/a", min_br))
    if (res.get("close_pos") or 0) < min_pos:
        fails.append("closed in the lower part of the day's range")
    res = dict(res, rs_all=rs, breadth=mk["breadth"], quality_ok=not fails, quality_fail=fails)
    if res.get("signal") == "Long" and fails and os.getenv("SWING_QUALITY_GATE", "flag").lower() == "on":
        res["signal"], res["reason"] = "Watch", "Breakout held back by the quality gate: " + "; ".join(fails)
    return res


@app.get("/api/swing")
@login_required
def swing_scan():
    """Swing read (daily candles) of the F&O scan leaders plus your picks. ?symbols=A,B limits it. Never places orders."""
    import swing

    raw = [x for x in re.split(r"[,\s]+", request.args.get("symbols", "").upper()) if x]
    daily = {}
    try:
        import fno_scan

        daily = {r["symbol"]: r for r in fno_scan.scan()["fno_pass"]}
    except Exception:
        pass
    rows, errors = [], {}
    for sym in _swing_symbols(raw, daily):
        hit = SWING_CACHE.get(sym)
        if hit and time.time() - hit[0] < 120:
            res = hit[1]
        else:
            try:
                resp = chart.__wrapped__(sym)
                if isinstance(resp, tuple):
                    raise RuntimeError("no daily candles")
                cp = resp.get_json()
                res = swing.analyze(cp["bars"], _vol_frac(cp["bars"][-1]["d"]) if cp.get("bars") else 1.0)
                if res:
                    res["patterns"] = [{"name": p.get("name"), "bias": p.get("bias"), "status": p.get("status"), "entry": p.get("entry"), "stop": p.get("stop"), "target": p.get("target")}
                                       for p in (cp.get("patterns") or [])][:4]
            except Exception as e:
                errors[sym] = str(e)[:100]
                continue
            SWING_CACHE[sym] = (time.time(), res)
        if not res:
            errors[sym] = "Fewer than 60 daily candles"
            continue
        d = daily.get(sym)
        rows.append({"symbol": sym, "daily_pass": bool(d), "rs": d["rs"] if d else None, "ex": d.get("ex") if d else None, **res})
    rank = {"Long": 0, "Watch": 1, "Wait": 2, "Avoid": 3}
    rows.sort(key=lambda r: (rank.get(r.get("signal"), 4) if r.get("short_signal") != "Short" else 0.5, not r["daily_pass"], -(r.get("rs") or 0)))
    return jsonify({"asof": now_ist().isoformat(timespec="seconds"), "mode": MODE, "rows": rows, "errors": errors,
                    "breadth": _swing_market()["breadth"], "gate": os.getenv("SWING_QUALITY_GATE", "flag").lower()})


SWING_AUTOARM_PATH = BASE / "swing_autoarm.json"


def _sw_autoarm_state():
    try:
        st = json.loads(SWING_AUTOARM_PATH.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    st["enabled"] = bool(st.get("enabled")) and st.get("date") == now_ist().date().isoformat()
    st["skip"] = list(st.get("skip") or []) if st.get("date") == now_ist().date().isoformat() else []
    return st


@app.get("/api/swing/autoarm")
@login_required
def sw_autoarm_get():
    return jsonify(_sw_autoarm_state())


@app.post("/api/swing/autoarm")
@login_required
def sw_autoarm_set():
    if INTRA_AUTO == "off":
        return bad("Auto trading is off (INTRA_AUTO=off)")
    on = bool((request.get_json(silent=True) or {}).get("enabled"))
    SWING_AUTOARM_PATH.write_text(json.dumps({"enabled": on, "date": now_ist().date().isoformat(), "armed": [], "note": "", "skip": _sw_autoarm_state()["skip"]}), encoding="utf-8")
    return jsonify(_sw_autoarm_state())


def _sw_autoarm_once():
    st = _sw_autoarm_state()
    n = now_ist()
    if not st["enabled"] or n.weekday() >= 5 or not (AUTOARM_FROM <= (n.hour, n.minute) < AUTOARM_TO) or not STATE.get("broker"):
        return
    with app.test_request_context("/api/swing"):
        rows = swing_scan.__wrapped__().get_json().get("rows", [])
    today = n.date().isoformat()
    taken = {r["symbol"] for r in _ir_load() if r.get("date") == today and r["state"] != "CANCELLED"}
    armed, note = list(st.get("armed", [])), st.get("note", "")
    for r in rows:
        if r.get("signal") != "Long" or not r.get("daily_pass") or not (r.get("entry") and r.get("stop") and r.get("t1")) or r["symbol"] in taken or r["symbol"] in st.get("skip", []):
            continue
        rule, err = _ir_add({"symbol": r["symbol"], "buy_at": r["entry"], "stop": r["stop"], "sell_at": r["t1"], "mode": "Swing"})
        if rule:
            armed.append(r["symbol"])
        elif err and "active rules" in err:
            note = "Stopped at the active-rule limit"
            break
    st.update({"armed": armed, "note": note, "date": today})
    SWING_AUTOARM_PATH.write_text(json.dumps(st), encoding="utf-8")


# --- Back test of the swing rules on your own 5paisa candles (read only) ---
BT_CACHE = {}


@app.get("/api/backtest")
@login_required
def backtest_run():
    """?symbols=A,B (default: your picks, first 30) &caps=0.5,1,2,3,5 (stop cap in percent) &hold=10 &cost=0.2. Never places orders."""
    import backtest

    broker = STATE["broker"]
    raw = [x for x in re.split(r"[,\s]+", request.args.get("symbols", "").upper()) if x]
    if not raw:
        try:
            raw = [p["symbol"] for p in picks_store.load()["picks"]]
        except Exception:
            raw = []
    syms = [x for x in dict.fromkeys(raw) if re.fullmatch(r"[A-Z0-9&\-]{1,20}", x)][:30]
    try:
        caps = tuple(sorted({max(0.26, min(20.0, float(c))) / 100.0 for c in request.args.get("caps", "0.5,1,2,3,5").split(",")}))
        hold, cost = max(1, min(60, int(request.args.get("hold", 10)))), max(0.0, min(2.0, float(request.args.get("cost", 0.2))))
    except ValueError:
        return bad("caps, hold and cost must be numbers")
    intra = request.args.get("mode") == "intraday"
    if intra and "cost" not in request.args:
        cost = 0.1
    key = (tuple(syms), caps, hold, cost, intra)
    hit = BT_CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return jsonify(hit[1])
    data, errors = {}, {}
    for sym in syms:
        try:
            if sym not in SCRIPS:
                SCRIPS[sym] = pick_scrip(sym) or broker.scrip_code(sym)
            bars = broker.history(SCRIPS[sym], 420)
            if bars and len(bars) >= 80:
                data[sym] = [{"d": b["date"], "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"], "v": b["volume"]} for b in bars]
            else:
                errors[sym] = "Fewer than 80 candles"
        except Exception as e:
            errors[sym] = str(e)[:100]
    out = backtest.run_intraday(data, cost_pct=cost) if intra else backtest.run(data, caps=caps, hold_max=hold, cost_pct=cost)
    out.update({"errors": errors, "hold_days": hold, "cost_pct": cost, "asof": now_ist().isoformat(timespec="seconds"),
                "note": ("Daily-candle stand-in for the intraday scan (it cannot replay 5-minute candles). Both tie orders are shown. " if intra else "") + "Stop is assumed to come first when one candle touches both stop and target. Entry needs the next day to trade up to the entry price. Prices are unadjusted for splits and bonuses."})
    BT_CACHE[key] = (time.time(), out)
    return jsonify(out)


# --- F&O + metals Minervini scan (read only) ---
@app.get("/api/fnoscan")
@login_required
def fnoscan():
    import fno_scan
    try:
        return jsonify(fno_scan.scan(force=request.args.get("refresh") == "1"))
    except Exception as e:
        return bad("F&O scan failed: %s" % e, 500)


if os.getenv("FNO_WATCH", "1") == "1" and os.getenv("MOCK_BROKER") != "1":
    import fno_scan as _fno_scan

    _fno_scan.watch()  # alerts when a new stock passes the F&O scan or joins your F&O list
    import commodity_auto as _commodity_auto

    _commodity_auto.watch(lambda: STATE["broker"])  # dry run only: logs commodity signals, sends no orders
    import fno_auto as _fno_auto

    _fno_auto.watch(lambda: STATE["broker"], lambda: _auto_capital() if STATE["broker"] else None, MAX_RISK_PCT)  # dry run only: F&O futures signals
    if os.getenv("LISTING_WATCH", "1") == "1":
        import new_listings as _new_listings

        _new_listings.watch()  # adds each new listing that meets the IPO criteria to the Screener


# ----------------------------------------------------------------------- automation (scan, alerts, auto-login)
import types

import automation
import scanner

AUTO = None


def _auto_capital():
    b = STATE["broker"]
    for row in (b.funds() or []) if b else []:
        for k, v in (row or {}).items():
            if re.fullmatch(r"(net)?available ?margin", str(k), re.I):
                try:
                    if float(v) > 0:
                        return float(v)
                except (TypeError, ValueError):
                    pass
    return None


def _auto_held():
    """Symbols you hold, have an open position in, or have a live trade for. Same field names as held_qty()."""
    out = set()
    b = STATE["broker"]
    if b is not None:
        def low(d):
            return {str(k).lower(): v for k, v in d.items()}

        def pos(v):
            try:
                return float(v or 0) > 0
            except (TypeError, ValueError):
                return False
        try:
            out |= {str(low(x).get("symbol", "")).upper() for x in b.holdings() if pos(low(x).get("quantity"))}
            out |= {str(low(x).get("scripname", "")).upper() for x in b.positions() if pos(low(x).get("netqty"))}
        except Exception:
            pass
    with TLOCK:
        out |= {t["params"]["symbol"].upper() for t in TRADES.values()
                if t.get("kind", "BUY") == "BUY" and t.get("status") not in ("NEW", "REJECTED", "DRY_RUN", "CANCELLED")}
    out.discard("")
    return out


def _auto_scrip(sym):
    code = pick_scrip(sym) or SCRIPS.get(sym)
    if code is None and STATE["broker"] is not None:
        try:
            code = SCRIPS[sym] = STATE["broker"].scrip_code(sym)
        except Exception:
            code = None
    return code


def _auto_history(sym):
    b = STATE["broker"]
    code = _auto_scrip(sym)
    if b is None or not code:
        raise RuntimeError("no broker or scrip code for %s" % sym)
    return b.history(code, 420)


def _auto_login(code, totp_code, pin):
    broker = make_broker()
    broker.login(code, totp_code, pin)
    with TLOCK:
        STATE["broker"], STATE["client_code"] = broker, code


def _auto_logout():
    with TLOCK:
        STATE["broker"], STATE["client_code"] = None, None


if os.getenv("AUTOMATION", "1") == "1":
    AUTO = automation.Automation(types.SimpleNamespace(
        now=now_ist, broker=lambda: STATE["broker"], login=_auto_login, logout=_auto_logout, scrip=_auto_scrip,
        history=_auto_history, capital=_auto_capital, held=_auto_held, max_risk_pct=MAX_RISK_PCT, mode=MODE,
        process_pending=process_pending))
    AUTO.start()


def _auto_submit(body, extra):
    return submit_trade(normalize(body), STATE["broker"], extra)


import autotrade  # noqa: E402
import notifier as _notifier  # noqa: E402

AUTOTRADER = None
if autotrade.mode() != "off" and os.getenv("MOCK_BROKER") != "1":
    AUTOTRADER = autotrade.AutoTrader(types.SimpleNamespace(
        now=now_ist, broker=lambda: STATE["broker"], capital=_auto_capital, held=_auto_held,
        picks=lambda: picks_store.load()["picks"], trades=lambda: list(TRADES.values()),
        submit=_auto_submit, max_risk_pct=MAX_RISK_PCT, max_order_value=MAX_ORDER_VALUE, notify=_notifier.notify))
    AUTOTRADER.start()


# ----------------------------------------------------------------------- one-click Buy / Sell next to each stock
def _pick(sym):
    for x in picks_store.load()["picks"]:
        if x["symbol"].upper() == sym:
            return x
    return None


def _sym(body):
    sym = str(body.get("symbol", "")).strip().upper()
    return sym if re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym) else None


@app.post("/api/quick/buy")
@login_required
def quick_buy():
    """Buy one pick now: LIMIT just above the live price, sized from MAX_RISK_PCT, pick's stop placed after the fill."""
    sym = _sym(request.get_json(silent=True) or {})
    pk = _pick(sym) if sym else None
    if not pk:
        return bad("That symbol is not in your picks")
    broker = STATE["broker"]
    try:
        scrip = pk.get("scrip_code") or pick_scrip(sym) or broker.scrip_code(sym)
        ltp = broker.ltp(scrip)
        cap = _auto_capital()
    except Exception as e:
        return bad("Could not read the price or margin: %s" % e, 502)
    if not ltp:
        return bad("No live price for %s" % sym, 502)
    if not cap:
        return bad("Could not read your available margin", 502)
    stop, limit = float(pk["stop"]), tick(ltp * 1.003)
    if ltp <= stop:
        return bad("Price %.2f is at or below the pick's stop %.2f" % (ltp, stop))
    qty = autotrade.size(cap, MAX_RISK_PCT, limit, stop, MAX_ORDER_VALUE)
    if qty < 1:
        return bad("Your risk limit (%.1f%%) leaves no whole share at %.2f with the stop at %.2f" % (MAX_RISK_PCT, limit, stop))
    try:
        p = normalize({"symbol": sym, "mode": pk.get("mode", "Swing"), "order_type": "LIMIT", "qty": qty, "entry": limit,
                       "stop": stop, "capital": cap, "scrip_code": scrip})
    except ValueError as e:
        return bad(str(e))
    t = submit_trade(p, broker)
    last = t["steps"][-1]["msg"] if t["steps"] else ""
    return jsonify({"ok": t["status"] not in ("REJECTED",), "status": t["status"], "qty": qty, "limit": limit, "message": last})


@app.post("/api/quick/sell")
@login_required
def quick_sell():
    """Sell what you hold in this stock at market. A stop-loss we placed is cancelled first; an unfilled entry is cancelled."""
    sym = _sym(request.get_json(silent=True) or {})
    if not sym:
        return bad("Invalid symbol")
    broker = STATE["broker"]
    with TLOCK:
        mine = [t for t in TRADES.values() if t["params"]["symbol"] == sym and t.get("kind", "BUY") == "BUY"
                and t["status"] in ("ENTRY_PLACED", "ACTIVE_WITH_STOP", "TRAILING")]
    msgs = []
    for t in mine:
        if t["status"] == "ENTRY_PLACED":
            t["cancel"].set()
            try:
                o = find_order(broker.orders(), t["entry_ids"])
                eid = exch_id(o)
                if eid and sends_orders():
                    broker.cancel(eid)
                t["status"] = "CANCELLED"
                log(t, "Entry order cancelled by your Sell button", "warn")
                msgs.append("Cancelled the pending entry")
            except Exception as e:
                return bad("Could not cancel the pending entry: %s" % e, 502)
        else:
            with t.setdefault("xlock", threading.RLock()):
                if not sends_orders():
                    msgs.append("DRY-RUN: would cancel the stop and sell %d at market" % t["params"]["qty"])
                    continue
                if not exit_everything(t, broker, "SOLD_MANUAL", "Manual sell"):
                    return bad("Could not exit %s: %s" % (sym, t["steps"][-1]["msg"]), 502)
                msgs.append("Stop cancelled and %d sold at market" % t["params"]["qty"])
    if mine:
        return jsonify({"ok": True, "message": "; ".join(msgs)})
    pk = _pick(sym) or {}
    mode = pk.get("mode", "Swing")
    try:
        have = held_qty(broker, sym, mode)
    except ValueError as e:
        return bad(str(e), 502)
    if have < 1:
        return bad("You hold no %s (%s)" % (sym, mode))
    if not sends_orders():
        return jsonify({"ok": True, "message": "DRY-RUN: would sell %d %s at market. Nothing was sent." % (have, sym)})
    try:
        scrip = pk.get("scrip_code") or pick_scrip(sym) or broker.scrip_code(sym)
        resp = broker.place(**payload("S", scrip, have, 0, mode == "Intraday", 0, "Q" + uuid.uuid4().hex[:6]))
    except Exception as e:
        resp = {"Status": -1, "Message": str(e)}
    if not resp_ok(resp):
        return bad("Sell rejected: %s" % resp_msg(resp), 502)
    return jsonify({"ok": True, "message": "Sold %d %s at market" % (have, sym)})


@app.get("/api/autotrade/status")
def autotrade_status():
    if AUTOTRADER is None:
        return jsonify({"mode": "off"})
    return jsonify(AUTOTRADER.status())


@app.post("/api/autotrade/pick")
@login_required
def autotrade_pick():
    body = request.get_json(silent=True) or {}
    sym = str(body.get("symbol", "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return bad("Invalid symbol")
    on = bool(body.get("on"))
    try:
        picks_store.set_fields(sym, auto_trade=True if on else None)
    except picks_store.PicksError as e:
        return bad(str(e))
    return jsonify({"symbol": sym, "auto_trade": on})


@app.get("/api/auto/status")
def auto_status():
    if AUTO is None:
        return jsonify({"enabled": False})
    return jsonify(AUTO.status())


@app.get("/api/auto/scan")
def auto_scan():
    return jsonify(scanner.load_saved() or {})


@app.post("/api/auto/run")
def auto_run():
    if AUTO is None:
        return bad("Automation is off (AUTOMATION=0)")
    job = str((request.get_json(silent=True) or {}).get("job", ""))
    if not AUTO.run_now(job):
        return bad("Unknown job, or it is already running", 409)
    return jsonify({"started": job})


# ----------------------------------------------------------------------- intraday auto buy / sell at your price targets
# INTRA_AUTO = off | dry | live   (default dry: watches and logs only; live also needs LIVE_TRADING=yes)
# One rule = buy when the price reaches buy_at, put the stop, sell everything when the price reaches sell_at.
# Rules are one-shot, for today only, run 09:20-15:10 IST, and the broker squares an Intraday position off at 15:15.
INTRA_AUTO = os.getenv("INTRA_AUTO", "dry").strip().lower()
INTRA_AUTO = INTRA_AUTO if INTRA_AUTO in ("off", "dry", "live") else "dry"
INTRA_MAX_RULES = int(os.getenv("INTRA_MAX_RULES", "5"))
INTRA_CHASE_PCT = float(os.getenv("INTRA_CHASE_PCT", "0.5"))  # skip the buy if the price is already this far above buy_at
INTRA_PATH = Path(__file__).with_name("intraday_rules.json")
_IRLOCK = threading.RLock()


def _ir_load():
    try:
        return json.loads(INTRA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _ir_save(rules):
    INTRA_PATH.write_text(json.dumps(rules, indent=1), encoding="utf-8")


def _ir_note(r, msg):
    r.setdefault("log", []).append("%s %s" % (now_ist().strftime("%H:%M:%S"), msg))
    r["log"] = r["log"][-8:]


def _ir_window():
    n = now_ist()
    return n.weekday() < 5 and (9, 20) <= (n.hour, n.minute) < (15, 10)


def _ir_step(broker):
    today = now_ist().date().isoformat()
    changed = False
    with _IRLOCK:
        rules = _ir_load()
        for r in rules:
            try:
                if r["state"] in ("ARMED", "BOUGHT", "DRY_BOUGHT") and r["date"] != today:
                    r["state"] = "EXPIRED"; _ir_note(r, "Expired (rule from an earlier day)"); changed = True
                    continue
                if r["state"] not in ("ARMED", "BOUGHT", "DRY_BOUGHT"):
                    continue
                n = now_ist()
                if r["state"] == "ARMED" and (n.hour, n.minute) >= (15, 10):
                    r["state"] = "EXPIRED"; _ir_note(r, "Expired at 15:10 without reaching the buy price"); changed = True
                    continue
                if not _ir_window():
                    continue
                scrip = _wl_scrip(broker, r["symbol"], "N")
                ltp = broker.ltp(scrip)
                if not ltp:
                    continue
                ltp = float(ltp)
                r["last"] = ltp
                if r.get("kind") == "sell":
                    if r["state"] == "ARMED" and ltp >= r["sell_at"]:
                        if INTRA_AUTO != "live":
                            r["state"] = "DRY_SOLD"; _ir_note(r, "DRY: would SELL what you hold in %s at about %.2f (target %.2f)" % (r["symbol"], ltp, r["sell_at"])); changed = True
                        else:
                            with app.test_request_context("/api/quick/sell", method="POST", json={"symbol": r["symbol"]}):
                                resp = quick_sell.__wrapped__()
                            if isinstance(resp, tuple):
                                r["state"] = "ERROR"; _ir_note(r, "Sell failed: %s" % str((resp[0].get_json() or {}).get("error", ""))[:120])
                            else:
                                r["state"] = "SOLD"; _ir_note(r, "SOLD: %s" % str((resp.get_json() or {}).get("message", ""))[:120])
                            changed = True
                    continue
                if r["state"] == "ARMED" and ltp >= r["buy_at"]:
                    if ltp > r["buy_at"] * (1 + INTRA_CHASE_PCT / 100):
                        r["state"] = "MISSED"; _ir_note(r, "Price %.2f is more than %.1f%% past the buy price: not chasing" % (ltp, INTRA_CHASE_PCT)); changed = True
                        continue
                    limit = tick(max(ltp, r["buy_at"]) * 1.001)
                    if not (r["stop"] < limit < r["sell_at"]):
                        r["state"] = "ERROR"; _ir_note(r, "Stop %.2f / buy %.2f / sell %.2f are not in order" % (r["stop"], limit, r["sell_at"])); changed = True
                        continue
                    if INTRA_AUTO != "live":
                        r["state"] = "DRY_BOUGHT"; _ir_note(r, "DRY: would BUY %s at about %.2f, stop %.2f, sell %.2f" % (r["symbol"], limit, r["stop"], r["sell_at"])); changed = True
                        continue
                    cap = _auto_capital()
                    qty = int(r["qty"]) if r.get("qty") else (autotrade.size(cap, MAX_RISK_PCT, limit, r["stop"], MAX_ORDER_VALUE) if cap else 0)
                    if qty < 1:
                        r["state"] = "ERROR"; _ir_note(r, "Risk limit leaves no whole share (or no margin read)"); changed = True
                        continue
                    p = normalize({"symbol": r["symbol"], "mode": r.get("mode", "Intraday"), "order_type": "LIMIT", "qty": qty, "entry": limit,
                                   "stop": r["stop"], "capital": cap or 0, "scrip_code": scrip,
                                   **({"trail_type": "PCT", "trail": r["trail_pct"]} if r.get("trail_pct") else {})})
                    t = submit_trade(p, broker)
                    r["trade_id"] = t["id"]; r["qty"] = qty
                    if t["status"] == "REJECTED":
                        r["state"] = "ERROR"; _ir_note(r, "Buy rejected: %s" % (t["steps"][-1]["msg"] if t["steps"] else ""))
                    else:
                        r["state"] = "BOUGHT"; _ir_note(r, "BUY x%d placed at limit %.2f (trade %s, status %s)" % (qty, limit, t["id"], t["status"]))
                    changed = True
                elif r["state"] == "DRY_BOUGHT":
                    tp = r.get("trail_pct")
                    if tp:
                        r["high"] = max(r.get("high") or r["buy_at"], ltp)
                        ts = max(r["stop"], tick(r["high"] * (1 - tp / 100)))
                        if ts > r.get("trail_stop", 0):
                            r["trail_stop"] = ts; changed = True
                            if ts > r["stop"]:
                                _ir_note(r, "DRY: trailing stop raised to %.2f (high %.2f)" % (ts, r["high"]))
                    if ltp >= r["sell_at"]:
                        r["state"] = "DRY_SOLD"; _ir_note(r, "DRY: would SELL at %.2f (target %.2f)" % (ltp, r["sell_at"])); changed = True
                    elif r.get("trail_stop") and r["trail_stop"] > r["stop"] and ltp <= r["trail_stop"]:
                        r["state"] = "DRY_SOLD"; _ir_note(r, "DRY: trailing stop hit, would SELL at %.2f (stop %.2f)" % (ltp, r["trail_stop"])); changed = True
                elif r["state"] == "BOUGHT":
                    t = TRADES.get(r.get("trade_id"))
                    if not t:
                        continue
                    if t.get("closed"):
                        r["state"] = "SOLD" if t["status"] == "TARGET" else "CLOSED"
                        _ir_note(r, "Position closed: %s" % t["status"]); changed = True
                    elif t["status"] in ("REJECTED", "EXPIRED", "EXPIRED_CANCELLED", "CANCELLED", "STOP_FAILED"):
                        r["state"] = "ERROR"; _ir_note(r, "Trade ended: %s" % t["status"]); changed = True
                    elif t["status"] in ("ACTIVE_WITH_STOP", "TRAILING") and ltp >= r["sell_at"]:
                        with t.setdefault("xlock", threading.RLock()):
                            if not t.get("closed") and exit_everything(t, broker, "TARGET", "Sell target %.2f reached at %.2f" % (r["sell_at"], ltp)):
                                r["state"] = "SOLD"; _ir_note(r, "SOLD at target %.2f (price %.2f)" % (r["sell_at"], ltp)); changed = True
            except Exception as e:  # one bad rule must not stop the others
                _ir_note(r, "Check failed: %s" % str(e)[:120]); changed = True
        if changed:
            _ir_save(rules)


def _ir_loop():
    while True:
        try:
            if INTRA_AUTO != "off" and STATE.get("broker") and any(r["state"] in ("ARMED", "BOUGHT", "DRY_BOUGHT") for r in _ir_load()):
                _ir_step(STATE["broker"])
        except Exception:
            pass
        time.sleep(5)


if os.getenv("MOCK_BROKER") != "1" and INTRA_AUTO != "off":
    threading.Thread(target=_ir_loop, daemon=True).start()


@app.get("/api/intraday/rules")
@login_required
def intra_rules():
    return jsonify({"mode": INTRA_AUTO, "live": INTRA_AUTO == "live" and sends_orders(), "window": _ir_window(), "rules": _ir_load()})


RULE_STOP_PCT = float(os.getenv("RULE_STOP_PCT", "0.5"))    # auto buy/sell rules: stop-loss % below the buy price
RULE_TP_PCT = float(os.getenv("RULE_TP_PCT", "2"))          # auto buy/sell rules: take profit % above the buy price
RULE_TRAIL_PCT = float(os.getenv("RULE_TRAIL_PCT", "0.5"))  # auto rules: trailing stop distance % below the highest price (0 = same as the stop gap)


def _ir_add(d):
    """Validate and store one auto buy/sell rule. Returns (rule, None) or (None, error message)."""
    sym = str(d.get("symbol", "")).upper()
    if INTRA_AUTO == "off":
        return None, "Intraday auto is off (INTRA_AUTO=off)"
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return None, "Pick a symbol"
    kind = str(d.get("kind", "both")).lower()
    kind = kind if kind in ("buy", "sell") else "both"
    rmode = "Swing" if str(d.get("mode", "")).lower() == "swing" else "Intraday"
    if kind == "sell":  # exit only: sells what you hold in this stock when the price reaches the target
        try:
            sell = float(d["sell_at"])
        except (KeyError, TypeError, ValueError):
            return None, "Sell price must be a number"
        if sell <= 0:
            return None, "Sell price must be above zero"
        with _IRLOCK:
            rules = _ir_load()
            if any(r["symbol"] == sym and r.get("kind") == "sell" and r["state"] == "ARMED" for r in rules):
                return None, "%s already has an active rule: cancel it first" % sym
            r = {"id": uuid.uuid4().hex[:8], "symbol": sym, "buy_at": 0, "stop": 0, "sell_at": tick(sell), "qty": None, "mode": rmode, "trail_pct": None, "kind": "sell",
                 "state": "ARMED", "date": now_ist().date().isoformat(), "created": now_ist().isoformat(timespec="seconds"), "log": []}
            _ir_note(r, "Armed sell-only (%s): sell what you hold at %.2f or above" % (INTRA_AUTO, r["sell_at"]))
            rules.append(r)
            _ir_save(rules[-60:])
        return r, None
    try:
        buy, stop = float(d["buy_at"]), float(d["stop"])
        sell = float(d["sell_at"]) if kind == "both" else buy * 3.0  # buy-only: no fixed target, the trailing stop is the exit
        qty = int(d["qty"]) if d.get("qty") else None
    except (KeyError, TypeError, ValueError):
        return None, "Buy price, stop and sell price are all required numbers"
    if not (0 < stop < buy < sell):
        return None, "Needs stop < buy price < sell price"
    if (buy - stop) / buy > (0.12 if rmode == "Swing" else 0.03):
        return None, "Stop is more than %d%% below the buy price: too wide for a %s trade" % (12 if rmode == "Swing" else 3, rmode.lower())
    if buy > 0:  # fixed risk and reward from the buy price (RULE_STOP_PCT / RULE_TP_PCT, 0 = keep the scan's own levels)
        if RULE_STOP_PCT > 0:
            stop = tick(buy * (1 - RULE_STOP_PCT / 100))
        if RULE_TP_PCT > 0 and kind == "both":
            sell = tick(buy * (1 + RULE_TP_PCT / 100))
    tp_in = d.get("trail_pct")
    if tp_in in (None, ""):
        trail_pct = None if os.getenv("RULE_TRAIL", "on") == "off" else (RULE_TRAIL_PCT if RULE_TRAIL_PCT > 0 else round(min(50.0, max(0.1, (buy - stop) / buy * 100)), 2))
    else:
        try:
            trail_pct = float(tp_in)
        except (TypeError, ValueError):
            return None, "Trail percent must be a number (0 = no trailing stop)"
        if trail_pct == 0:
            trail_pct = None
        elif not (0.1 <= trail_pct <= 50):
            return None, "Trail percent must be between 0.1 and 50 (or 0 for none)"
    with _IRLOCK:
        rules = _ir_load()
        live = [r for r in rules if r["state"] in ("ARMED", "BOUGHT", "DRY_BOUGHT")]
        if len(live) >= INTRA_MAX_RULES:
            return None, "Already %d active rules (INTRA_MAX_RULES)" % INTRA_MAX_RULES
        if any(r["symbol"] == sym for r in live):
            return None, "%s already has an active rule: cancel it first" % sym
        r = {"id": uuid.uuid4().hex[:8], "symbol": sym, "buy_at": tick(buy), "stop": tick(stop), "sell_at": tick(sell), "qty": qty, "mode": rmode, "trail_pct": trail_pct, "kind": kind,
             "state": "ARMED", "date": now_ist().date().isoformat(), "created": now_ist().isoformat(timespec="seconds"), "log": []}
        tr_txt = ("trailing stop %.2f%% below the high" % trail_pct) if trail_pct else "no trailing stop"
        if kind == "buy":
            _ir_note(r, "Armed buy-only (%s): buy at %.2f, stop %.2f, no fixed target, %s" % (INTRA_AUTO, r["buy_at"], r["stop"], tr_txt))
        else:
            _ir_note(r, "Armed (%s): buy at %.2f, stop %.2f, sell at %.2f, %s" % (INTRA_AUTO, r["buy_at"], r["stop"], r["sell_at"], tr_txt))
        rules.append(r)
        _ir_save(rules[-60:])
    return r, None




@app.post("/api/intraday/rules")
@login_required
def intra_rule_add():
    r, e = _ir_add(request.get_json(silent=True) or {})
    return bad(e) if e else jsonify({"ok": True, "rule": r})


# --- Server-side auto-arm: for today only, arms a rule for every Long + daily-pass signal, even with the page closed ---
AUTOARM_PATH = BASE / "intraday_autoarm.json"
AUTOARM_FROM, AUTOARM_TO = (9, 20), (14, 30)


def _autoarm_state():
    try:
        st = json.loads(AUTOARM_PATH.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    st["enabled"] = bool(st.get("enabled")) and st.get("date") == now_ist().date().isoformat()  # switches itself off the next day
    st["skip"] = list(st.get("skip") or []) if st.get("date") == now_ist().date().isoformat() else []
    return st


@app.get("/api/intraday/autoarm")
@login_required
def autoarm_get():
    return jsonify(_autoarm_state())


@app.post("/api/intraday/autoarm")
@login_required
def autoarm_set():
    if INTRA_AUTO == "off":
        return bad("Intraday auto is off (INTRA_AUTO=off)")
    on = bool((request.get_json(silent=True) or {}).get("enabled"))
    AUTOARM_PATH.write_text(json.dumps({"enabled": on, "date": now_ist().date().isoformat(), "armed": [], "note": "", "skip": _autoarm_state()["skip"]}), encoding="utf-8")
    return jsonify(_autoarm_state())


def _autoarm_once():
    st = _autoarm_state()
    n = now_ist()
    if not st["enabled"] or n.weekday() >= 5 or not (AUTOARM_FROM <= (n.hour, n.minute) < AUTOARM_TO) or not STATE.get("broker"):
        return
    with app.test_request_context("/api/intraday"):
        rows = intraday_scan.__wrapped__().get_json().get("rows", [])
    today = n.date().isoformat()
    taken = {r["symbol"] for r in _ir_load() if r.get("date") == today and r["state"] != "CANCELLED"}
    armed, note = list(st.get("armed", [])), st.get("note", "")
    for r in rows:
        if r.get("signal") != "Long" or not r.get("daily_pass") or not (r.get("entry") and r.get("stop") and r.get("t1")) or r["symbol"] in taken or r["symbol"] in st.get("skip", []):
            continue
        rule, err = _ir_add({"symbol": r["symbol"], "buy_at": r["entry"], "stop": r["stop"], "sell_at": r["t1"], "mode": "Intraday"})
        if rule:
            armed.append(r["symbol"])
        elif err and "active rules" in err:
            note = "Stopped at the active-rule limit"
            break
    st.update({"armed": armed, "note": note, "date": today})
    AUTOARM_PATH.write_text(json.dumps(st), encoding="utf-8")


def _set_skip(path, state_fn, keys):
    d = request.get_json(silent=True) or {}
    sym = str(d.get("symbol", "")).upper()
    if not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return bad("Symbol is not valid")
    st = state_fn()
    skip = [s for s in st["skip"] if s != sym] + ([sym] if d.get("skip") else [])
    raw = {k: st.get(k) for k in keys}
    raw.update({"date": now_ist().date().isoformat(), "skip": skip, "enabled": st["enabled"]})
    path.write_text(json.dumps(raw), encoding="utf-8")
    return jsonify(state_fn())


@app.post("/api/swing/autoarm/skip")
@login_required
def sw_autoarm_skip():
    """Switch auto-arm off or on for one stock, today only. {symbol, skip: true|false}"""
    return _set_skip(SWING_AUTOARM_PATH, _sw_autoarm_state, ("armed", "note"))


@app.post("/api/intraday/autoarm/skip")
@login_required
def autoarm_skip():
    """Switch auto-arm off or on for one stock, today only. {symbol, skip: true|false}"""
    return _set_skip(AUTOARM_PATH, _autoarm_state, ("armed", "note"))


def _autoarm_loop():
    while True:
        try:
            _autoarm_once()
        except Exception:
            pass
        try:
            _sw_autoarm_once()
        except Exception:
            pass
        time.sleep(45)


if os.getenv("MOCK_BROKER") != "1" and INTRA_AUTO != "off":
    threading.Thread(target=_autoarm_loop, daemon=True).start()


@app.post("/api/intraday/rules/cancel")
@login_required
def intra_rule_cancel():
    rid = str((request.get_json(silent=True) or {}).get("id", ""))
    with _IRLOCK:
        rules = _ir_load()
        r = next((x for x in rules if x["id"] == rid), None)
        if not r:
            return bad("No such rule", 404)
        if r["state"] == "BOUGHT":
            return bad("Already bought: sell it from Orders or the Trade Desk (the stop is on)")
        if r["state"] in ("ARMED", "DRY_BOUGHT"):
            r["state"] = "CANCELLED"; _ir_note(r, "Cancelled by you")
            _ir_save(rules)
    return jsonify({"ok": True})


# --- Daily Intraday CSV: written to ./Intraday/ after the close (weekdays, 15:40 IST) and on demand ---
INTRA_DIR = BASE / "Intraday"
INTRA_CSV_AT = (15, 40)


def _intra_write_csv():
    import csv

    with app.test_request_context("/api/intraday"):
        d = intraday_scan.__wrapped__().get_json()
    rows = d.get("rows", [])
    if not rows:
        raise RuntimeError("scan returned no rows")
    INTRA_DIR.mkdir(exist_ok=True)
    day = (rows[0].get("date") or now_ist().date().isoformat())
    path = INTRA_DIR / ("intraday_scan_%s.csv" % day)
    cols = ["symbol", "signal", "short_signal", "daily_pass", "last", "vwap", "ema10", "ema20", "orh", "orl", "rvol", "entry", "stop", "t1", "t2", "risk_pct", "reason"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Stock", "Signal", "Daily pass", "Last", "VWAP", "10 EMA", "OR high", "OR low", "RVol", "Buy at", "Stop", "T1", "T2", "Risk %", "Reason"])
        for r in rows:
            w.writerow([("Yes" if r.get(c) else "No") if c == "daily_pass" else ("" if r.get(c) is None else r.get(c)) for c in cols])
    return path


@app.post("/api/intraday/export")
@login_required
def intra_export():
    try:
        return jsonify({"ok": True, "file": str(_intra_write_csv())})
    except Exception as e:
        return bad("Export failed: %s" % e)


def _intra_csv_loop():
    done = None
    while True:
        try:
            n = now_ist()
            if n.weekday() < 5 and (n.hour, n.minute) >= INTRA_CSV_AT and done != n.date() and STATE.get("broker"):
                _intra_write_csv()
                done = n.date()
        except Exception:
            pass
        time.sleep(60)


if os.getenv("MOCK_BROKER") != "1":
    threading.Thread(target=_intra_csv_loop, daemon=True).start()


if __name__ == "__main__":
    print("Mode: %s  (open http://127.0.0.1:5000)" % MODE)
    try:  # waitress is a production server and avoids Flask's development-server warning
        from waitress import serve

        serve(app, host="127.0.0.1", port=5000, threads=8)
    except ImportError:
        app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)

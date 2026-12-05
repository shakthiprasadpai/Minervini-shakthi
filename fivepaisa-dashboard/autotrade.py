"""Automatic entries for picks you have switched on (Auto column). Exits (stop-loss, targets, square-off) are in app.py.

AUTOTRADE=off | dry | live   (default dry). dry = decide and alert, send nothing. live = send real orders
(they still need LIVE_TRADING=yes and obey MAX_RISK_PCT / MAX_ORDER_VALUE).

Rules, checked every AUTOTRADE_POLL_SECS (default 20) on weekdays between 09:20 and the entry cut-off:
  * only picks with auto_trade on, once per symbol per day, nothing you already hold or have a live trade in
  * breakout picks (STOP_ENTRY): buy when price is at or above the entry and not more than 1% above it (no chasing)
  * pullback picks (LIMIT): buy when price is at or below the entry (within 0.2%) and still above the stop
  * stop no more than 8% below the entry; quantity from MAX_RISK_PCT of available margin, capped by MAX_ORDER_VALUE
  * at most AUTOTRADE_MAX_TRADES entries a day (default 3); no new entries once the day's losses reach
    AUTOTRADE_MAX_DAILY_LOSS_PCT of capital (default 2). A stopped-out trade counts as the loss at its stop.
Not checked here: volume on the breakout (not known early in the day) and the Nifty filter. Educational tool, not advice.
"""
import datetime as dt
import json
import math
import os
import threading
from pathlib import Path

BASE = Path(__file__).parent
STATE_PATH = BASE / "autotrade_state.json"
MAX_STOP_PCT = 8.0
CHASE_PCT = 1.0
PULLBACK_TOL_PCT = 0.2


def intraday_trail_pct(p):
    """Intraday trail: half the stock's daily ATR as a percent of price, kept between 0.6% and 2% (INTRADAY_TRAIL_PCT if no ATR)."""
    try:
        v = 0.5 * float(p["atr"]) / float(p["entry"]) * 100
        return round(min(2.0, max(0.6, v)), 2)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return _f("INTRADAY_TRAIL_PCT", 1.0)


def _f(k, d):
    try:
        return float(os.getenv(k, d))
    except ValueError:
        return float(d)


def mode():
    m = os.getenv("AUTOTRADE", "dry").strip().lower()
    return m if m in ("off", "dry", "live") else "dry"


def decide(pick, ltp, now):
    """('buy', limit_price, why) or ('wait', None, why). Pure function: easy to test."""
    entry, stop = float(pick["entry"]), float(pick["stop"])
    if not ltp or ltp <= 0:
        return "wait", None, "no price"
    if (entry - stop) / entry * 100 > MAX_STOP_PCT:
        return "wait", None, "stop is %.1f%% below entry, over the %.0f%% limit" % ((entry - stop) / entry * 100, MAX_STOP_PCT)
    if ltp <= stop:
        return "wait", None, "price is at or below the stop"
    if str(pick.get("order_type", "STOP_ENTRY")) == "STOP_ENTRY":
        if ltp < entry:
            return "wait", None, "below the trigger %.2f" % entry
        if ltp > entry * (1 + CHASE_PCT / 100):
            return "wait", None, "already more than %.0f%% above the trigger, not chasing" % CHASE_PCT
        return "buy", min(ltp * 1.003, entry * (1 + CHASE_PCT / 100)), "price %.2f crossed the trigger %.2f" % (ltp, entry)
    if ltp > entry * (1 + PULLBACK_TOL_PCT / 100):
        return "wait", None, "above the pullback entry %.2f" % entry
    return "buy", entry, "price %.2f reached the pullback entry %.2f" % (ltp, entry)


def size(capital, risk_pct, entry, stop, max_value):
    q = int(math.floor(capital * risk_pct / 100.0 / (entry - stop)))
    if max_value:
        q = min(q, int(max_value // entry))
    return max(q, 0)


class AutoTrader:
    """ctx members: now(), broker(), capital(), held(), picks() -> list, trades() -> list of trade dicts,
    submit(body, extra) -> trade dict, normalize(body) -> params, max_risk_pct, max_order_value, notify(subject, text)."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.RLock()
        self.log = []
        self.stop = threading.Event()
        self.state = self._load()

    # ---------------------------------------------------------------- state
    def _today(self):
        return self.ctx.now().date().isoformat()

    def _load(self):
        try:
            s = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if s.get("date") == self._today():
                return s
        except Exception:
            pass
        return {"date": self._today(), "entries": []}

    def _save(self):
        try:
            STATE_PATH.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        except Exception:
            pass

    def _roll(self):
        if self.state.get("date") != self._today():
            self.state = {"date": self._today(), "entries": []}
            self._save()

    def note(self, msg, level="info"):
        with self.lock:
            self.log.append({"t": self.ctx.now().strftime("%H:%M:%S"), "msg": msg, "level": level})
            del self.log[:-60]

    def status(self):
        with self.lock:
            return {"mode": mode(), "date": self.state["date"], "entries": list(self.state["entries"]),
                    "max_trades": int(_f("AUTOTRADE_MAX_TRADES", 3)), "max_daily_loss_pct": _f("AUTOTRADE_MAX_DAILY_LOSS_PCT", 2),
                    "loss_today": round(self.loss_today(), 2), "log": list(self.log[-30:]),
                    "enabled_picks": [p["symbol"] for p in self.ctx.picks() if p.get("auto_trade")]}

    # ---------------------------------------------------------------- rules
    def loss_today(self):
        """Estimated realised loss today: each auto trade that was stopped out counts as (entry - stop) x quantity."""
        total = 0.0
        syms = {e["symbol"] for e in self.state["entries"]}
        for t in self.ctx.trades():
            p = t.get("params") or {}
            if t.get("auto") and p.get("symbol") in syms and t.get("status") in ("STOPPED_OUT", "STOP_LOST"):
                total += max(0.0, (p["entry"] - p["stop"]) * p["qty"])
        return total

    def window_open(self):
        n = self.ctx.now()
        return n.weekday() < 5 and dt.time(9, 20) <= n.time() <= dt.time(14, 45)

    def tick_once(self):
        """One pass. Returns the list of symbols acted on (bought or would-have-bought)."""
        self._roll()
        m = mode()
        b = self.ctx.broker()
        if m == "off" or b is None or not self.window_open():
            return []
        picks = [p for p in self.ctx.picks() if p.get("auto_trade") and p.get("scrip_code")]
        done = {e["symbol"] for e in self.state["entries"]}
        held = set(self.ctx.held() or ())
        todo = [p for p in picks if p["symbol"] not in done and p["symbol"] not in held]
        if not todo:
            return []
        cap = self.ctx.capital()
        if not cap:
            self.note("Cannot read available margin, skipping this pass", "warn")
            return []
        max_trades = int(_f("AUTOTRADE_MAX_TRADES", 3))
        if len(self.state["entries"]) >= max_trades:
            return []
        loss, limit = self.loss_today(), cap * _f("AUTOTRADE_MAX_DAILY_LOSS_PCT", 2) / 100
        if loss >= limit > 0:
            if not self.state.get("loss_halt"):
                self.state["loss_halt"] = True
                self._save()
                self.note("Daily loss limit reached (Rs %.0f of Rs %.0f). No more auto entries today." % (loss, limit), "error")
                self.ctx.notify("AUTO-TRADE HALTED", "Daily loss limit reached: Rs %.0f (limit Rs %.0f). No more auto entries today." % (loss, limit))
            return []
        try:
            quotes = b.quotes([int(p["scrip_code"]) for p in todo]) or {}
        except Exception as e:
            self.note("Price check failed: %s" % e, "warn")
            return []
        acted = []
        for p in todo:
            if len(self.state["entries"]) >= max_trades:
                break
            ltp = (quotes.get(int(p["scrip_code"])) or {}).get("ltp")
            if p.get("mode") == "Intraday" and self.ctx.now().time() > dt.time(14, 30):
                continue
            act, px, why = decide(p, ltp, self.ctx.now())
            if act != "buy":
                continue
            q = size(cap, self.ctx.max_risk_pct, px, float(p["stop"]), self.ctx.max_order_value)
            if q < 1:
                self.note("%s: risk limit leaves no whole share at %.2f" % (p["symbol"], px), "warn")
                continue
            body = {"symbol": p["symbol"], "mode": p.get("mode", "Swing"), "order_type": "LIMIT", "qty": q,
                    "entry": round(px, 2), "stop": p["stop"], "capital": cap, "scrip_code": p["scrip_code"]}
            tp = intraday_trail_pct(p) if p.get("mode") == "Intraday" else p.get("trail_pct")
            if tp:  # trailing stop below the highest price after the fill: tight for intraday, p["trail_pct"] for swing
                body["trail_type"], body["trail"] = "PCT", float(tp)
            extra = {"auto": True, "exit": {"t1": p.get("t1"), "t2": p.get("t2"), "square": p.get("mode") == "Intraday"}}
            rec = {"symbol": p["symbol"], "time": self.ctx.now().strftime("%H:%M:%S"), "qty": q, "limit": body["entry"], "mode": m}
            if m == "dry":
                rec["result"] = "dry run: would buy"
                self.note("DRY RUN: would BUY %s x%d limit %.2f, stop %.2f (%s)" % (p["symbol"], q, body["entry"], p["stop"], why), "warn")
                self.ctx.notify("AUTO DRY-RUN %s" % p["symbol"], "Would buy %d at limit %.2f, stop %.2f, T1 %s, T2 %s. %s." % (q, body["entry"], p["stop"], p.get("t1"), p.get("t2"), why))
            else:
                try:
                    t = self.ctx.submit(body, extra)
                    rec["result"] = t.get("status")
                    self.note("BUY %s x%d limit %.2f, stop %.2f (%s) -> %s" % (p["symbol"], q, body["entry"], p["stop"], why, t.get("status")), "ok")
                except Exception as e:
                    rec["result"] = "failed: %s" % str(e)[:100]
                    self.note("BUY %s failed: %s" % (p["symbol"], e), "error")
            with self.lock:
                self.state["entries"].append(rec)
                self._save()
            acted.append(p["symbol"])
        return acted

    # ---------------------------------------------------------------- thread
    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        every = max(5.0, _f("AUTOTRADE_POLL_SECS", 20))
        self.note("Auto-trade is %s. Switch picks on with the Auto box." % mode().upper())
        while not self.stop.wait(every):
            try:
                self.tick_once()
            except Exception as e:  # never let a bad pass kill the loop
                self.note("Auto-trade pass failed: %s: %s" % (type(e).__name__, e), "error")

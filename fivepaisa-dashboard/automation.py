"""Scheduler for the Trade Desk: auto-login, daily scan, pick sync and alerts. Nothing in here places an order.

Daily timetable (IST, Monday to Friday):
  every minute   log in (TOTP generated in code) if logged out; every 5 min check the session is alive
  08:45          PRE-MARKET   re-check every pick against the template, refresh numbers, add/drop picks, send the morning summary
  09:15-15:30    ALERTS       entry / pullback / stop / T1 / T2 / circuit alerts from live quotes (every ALERT_POLL_SECS)
  18:30 on       AFTER-CLOSE  download the day's bhavcopy, run the market scan, update the shortlist, send the evening summary
                              (retried every 20 minutes until 22:30 if NSE has not posted the file yet)

The app passes in `ctx`, an object with these members (so this file never imports the Flask app):
  now() -> aware datetime in IST         broker() -> logged-in broker or None
  login(code, totp, pin)                 logout()
  scrip(symbol) -> scrip code or None    history(symbol) -> daily candles (5paisa)
  capital() -> available margin or None  held() -> set of symbols you hold or have a live trade in
  max_risk_pct, mode
"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import struct
import threading
import time
from pathlib import Path

import alerts
import picks_store
import scanner

BASE = Path(__file__).parent
STATE_PATH = BASE / "automation_state.json"


# ----------------------------------------------------------------------------- TOTP (RFC 6238)
def totp(secret, at=None, digits=6, step=30):
    s = str(secret).replace(" ", "").replace("-", "").upper()
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    h = hmac.new(key, struct.pack(">Q", int((time.time() if at is None else at) // step)), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


# ----------------------------------------------------------------------------- pick sync
def read_watchlist(path=None):
    """watchlist.csv: one SYMBOL[,Cap] per line (used only when the bhavcopy folder is too short for a full scan)."""
    p = Path(path or BASE / "watchlist.csv")
    out = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            parts = [x.strip() for x in line.split(",")]
            if parts and parts[0] and not parts[0].startswith("#"):
                out.append((parts[0].upper(), parts[1].title() if len(parts) > 1 and parts[1].title() in picks_store.CAPS else "Small"))
    return out


def verify_scrip(broker, code, close, tol=0.10):
    """A scrip code from a bhavcopy file is only trusted after the live quote for it is close to that stock's close."""
    q = (broker.quotes([int(code)]) or {}).get(int(code)) or {}
    ltp = q.get("ltp")
    return bool(ltp and close and abs(float(ltp) / float(close) - 1) <= tol)


def sync_picks(result, protected=(), broker=None, asof=None, replan=True):
    """Apply a scan result to picks.json.
      - new qualifiers fill free slots per bucket (default 2 each, plus IPO); they are tagged auto=True
      - an auto pick that still passes keeps its slot; one that fails or is displaced is dropped with a reason,
        unless it is protected (open trade / Triggered)
      - manual picks are never removed: they get fresh numbers, and a failing template is only reported
      - entry/stop/targets are rebuilt only for auto picks that are still Planning (never once triggered or held)
    Returns a report dict. Does nothing destructive when the scan was not a full-market scan."""
    c = scanner.cfg()
    protected = {s.upper() for s in protected}
    data = picks_store.load()
    picks = {p["symbol"].upper(): p for p in data["picks"]}
    rep = {"added": [], "dropped": [], "kept": [], "flagged": [], "replanned": [], "errors": [], "full_scan": False}
    asof = asof or result.get("asof")
    full = result.get("mode") == "market" and result.get("rs_universe", 0) >= 100
    rep["full_scan"] = full
    min_rs = c["min_rs"]

    # 1. refresh numbers + RS on every current pick; decide who still qualifies
    still_ok, fails = {}, {}
    for sym, p in picks.items():
        info = result.get("picks", {}).get(sym)
        if not info or "metrics" not in info:
            if info and info.get("error"):
                rep["errors"].append("%s: %s" % (sym, info["error"]))
            continue
        failed = list(info["failed"])
        rs = info.get("rs")
        if rs is not None and rs["value"] < min_rs:
            failed.append("RS %d < %d" % (rs["value"], min_rs))
        still_ok[sym], fails[sym] = not failed, failed
        can_replan = bool(replan and p.get("auto") and p.get("status", "Planning") == "Planning" and sym not in protected)
        try:
            picks_store.apply_scan(sym, info["metrics"], rs, asof, replan=can_replan,
                                   source="local bhavcopy percentile (40/30/30) vs %d liquid stocks" % result.get("rs_universe", 0))
            if can_replan:
                rep["replanned"].append(sym)
            picks_store.set_fields(sym, tpl_failed=failed or None)
        except (picks_store.PicksError, ValueError) as e:
            rep["errors"].append("%s: %s" % (sym, e))
        if failed and not p.get("auto"):
            rep["flagged"].append({"symbol": sym, "failed": failed})

    if not full:
        rep["note"] = "Not a full-market scan (%s): picks were refreshed but none added or dropped." % (result.get("note") or result.get("mode"))
        return rep

    # 2. drop auto picks that no longer qualify
    per_bucket = c["per_bucket"]
    kept_per_bucket = {}
    for sym, p in list(picks.items()):
        if not p.get("auto"):
            continue
        bucket = "IPO" if p.get("ipo") else p.get("cap")
        if sym not in still_ok or still_ok[sym]:     # still qualifies, or no data today (never drop on missing data)
            kept_per_bucket[bucket] = kept_per_bucket.get(bucket, 0) + 1
            continue
        if sym in protected or p.get("status") == "Triggered":
            rep["kept"].append({"symbol": sym, "why": "open trade or Triggered"})
            kept_per_bucket[bucket] = kept_per_bucket.get(bucket, 0) + 1
            continue
        reason = "failed: " + ", ".join(fails.get(sym) or ["template"])
        picks_store.drop_pick(sym, reason, asof)
        rep["dropped"].append({"symbol": sym, "reason": reason})

    # 3. fill free slots with the best new qualifiers
    for bucket, items in result.get("_passers_full", {}).items():
        free = per_bucket - kept_per_bucket.get(bucket, 0)
        for it in items:
            if free <= 0:
                break
            sym = it["symbol"].upper()
            if sym in picks:
                continue
            try:
                picks_store.add_pick(sym, it["name"], it["cap"], it["close"], it["hi52"], it["lo52"], it["atr"], it["sma50"], it["sma200"],
                                     sma150=it["sma150"], sma200_prev=it["sma200_prev"], mode="Swing", segment="",
                                     pattern="Auto-qualified by the daily scan: template passed, RS %s" % (it["rs"] or {}).get("value", "n/a"),
                                     note="Added automatically on %s. Check the live price and news before trading." % asof,
                                     ipo=bool(it["ipo"]), asof=asof)
                fields = {"auto": True, "auto_asof": str(asof)}
                if it.get("token"):
                    fields.update(scrip_code=int(it["token"]), scrip_verified=False)
                picks_store.set_fields(sym, **fields)
                if it.get("rs"):
                    picks_store.apply_scan(sym, None, it["rs"], asof, source="local bhavcopy percentile (40/30/30) vs %d liquid stocks" % result.get("rs_universe", 0))
                rep["added"].append({"symbol": sym, "cap": it["cap"], "ipo": bool(it["ipo"]), "rs": (it["rs"] or {}).get("value")})
                free -= 1
            except picks_store.PicksError as e:
                rep["errors"].append("%s: %s" % (sym, e))

    # 4. confirm scrip codes taken from the files against a live quote
    if broker is not None:
        for p in picks_store.load()["picks"]:
            if p.get("auto") and p.get("scrip_code") and p.get("scrip_verified") is False:
                try:
                    if verify_scrip(broker, p["scrip_code"], p["close"]):
                        picks_store.set_fields(p["symbol"], scrip_verified=True)
                    else:
                        picks_store.set_fields(p["symbol"], scrip_verified=False,
                                               note=(p.get("note", "") + " Scrip code not confirmed by a live quote: enter it in the ticket.").strip())
                except Exception as e:
                    rep["errors"].append("%s scrip check: %s" % (p["symbol"], str(e)[:80]))
    return rep


# ----------------------------------------------------------------------------- the scheduler
class Automation:
    last_scan = None

    def __init__(self, ctx, notifier=None):
        self.ctx = ctx
        self.notifier = notifier or alerts.Notifier()
        self.lock = threading.RLock()
        self.running = set()
        self.log = []
        self.jobs = {}
        self.login_info = {"fails": 0, "next": 0.0, "last_ok": None, "last_error": ""}
        self.health_at = 0.0
        self.alert_at = 0.0
        self.retry_at = {}
        self.cap_cache = (0.0, None)
        try:
            self.state = json.loads(STATE_PATH.read_text())
        except Exception:
            self.state = {"done": {}}
        self.alert_state = alerts.load_state()
        self.alert_state.setdefault("sent", {})
        self.alert_state.setdefault("tpl", {})

    # -- plumbing
    def _log(self, msg):
        line = "%s  %s" % (self.ctx.now().strftime("%d %b %H:%M:%S"), msg)
        with self.lock:
            self.log = (self.log + [line])[-60:]
        print("[auto] " + line)

    def _done(self, name, day=None):
        return self.state["done"].get(name) == str(day or self.ctx.now().date())

    def _mark(self, name):
        self.state["done"][name] = str(self.ctx.now().date())
        try:
            STATE_PATH.write_text(json.dumps(self.state))
        except OSError:
            pass

    def _job(self, name, fn, *a):
        """Run fn in a thread unless the same job is already running."""
        with self.lock:
            if name in self.running:
                return False
            self.running.add(name)
        info = self.jobs.setdefault(name, {})
        info["last_run"] = self.ctx.now().isoformat(timespec="seconds")
        info["state"] = "running"

        def run():
            try:
                msg = fn(*a)
                info.update(state="ok", message=str(msg or "")[:300])
                self._log("%s: %s" % (name, msg or "done"))
            except Exception as e:
                info.update(state="error", message=("%s: %s" % (type(e).__name__, e))[:300])
                self._log("%s FAILED: %s: %s" % (name, type(e).__name__, e))
                self.retry_at[name] = time.time() + 600   # a failing job is retried every 10 minutes, not every tick
            finally:
                with self.lock:
                    self.running.discard(name)
        threading.Thread(target=run, daemon=True, name="auto-" + name).start()
        return True

    # -- login and health
    def login_step(self):
        ctx, now = self.ctx, time.time()
        code, pin, secret = os.getenv("CLIENT_CODE", ""), os.getenv("LOGIN_PIN", ""), os.getenv("TOTP_SECRET", "")
        if os.getenv("AUTO_LOGIN", "0") != "1" or not (code and pin):
            return
        if ctx.broker() is None:
            if now < self.login_info["next"]:
                return
            try:
                ctx.login(code, totp(secret) if secret else "000000", pin)
                self.login_info.update(fails=0, last_ok=ctx.now().isoformat(timespec="seconds"), last_error="")
                self._log("auto-login OK")
            except Exception as e:
                f = self.login_info["fails"] = self.login_info["fails"] + 1
                self.login_info["last_error"] = str(e)[:200]
                wait = 35 if f < 3 else 900   # a TOTP code works once per 30 s window: retry in the next one, then back off
                self.login_info["next"] = now + wait
                self._log("auto-login failed (%d): %s" % (f, str(e)[:120]))
                if f == 3:
                    self.notifier.send("Trade Desk could not log in to 5paisa 3 times in a row: %s. Check CLIENT_CODE, LOGIN_PIN and TOTP_SECRET in .env." % str(e)[:120], kind="login")
        elif now - self.health_at > 300:
            self.health_at = now
            try:
                ctx.broker().funds()
            except Exception as e:
                if any(w in str(e).lower() for w in ("401", "token", "session", "expired", "unauthor")):
                    self._log("session expired, logging in again")
                    ctx.logout()
                    self.login_info["next"] = 0

    # -- the scan job
    def _scan_and_sync(self, kind):
        ctx = self.ctx
        broker = ctx.broker()
        symbols = [p["symbol"] for p in picks_store.load()["picks"]]

        def fallback(sym):
            if broker is None:
                raise RuntimeError("not logged in")
            return ctx.history(sym)
        result = scanner.scan(picks=symbols, fallback=fallback if broker else None, watch=read_watchlist())
        protected = set(ctx.held()) if broker else set()
        rep = sync_picks(result, protected, broker, result.get("asof"))
        scanner.save(result)
        tpl_alerts, self.alert_state["tpl"] = alerts.template_alerts(result.get("picks"), self.alert_state.get("tpl"), scanner.cfg()["min_rs"])
        for a in tpl_alerts:
            self.notifier.send(a["text"], kind="template")
        margin = None
        try:
            margin = ctx.capital() if broker else None
        except Exception:
            pass
        self.notifier.send(alerts.morning_summary(result, rep, margin), subject="Trade Desk %s summary" % kind, kind="summary")
        alerts.save_state(self.alert_state)
        self.last_scan = {"asof": result.get("asof"), "report": rep, "mode": result.get("mode"), "source": result.get("source")}
        return "%s scan: %d added, %d dropped, %d flagged (data to %s, %s)" % (
            kind, len(rep["added"]), len(rep["dropped"]), len(rep["flagged"]), result.get("asof"), result.get("mode"))

    def _ensure_data(self, force=False):
        """Download missing bhavcopy days (and a fresh mcap file when the newest is over 14 days old). Returns a short text."""
        today = self.ctx.now().date()
        got = scanner.sync_local(today=today, log=self._log)
        mc = None
        try:
            nm = scanner.newest_mcap()
            if nm is None or (today - nm).days > 14 or force:   # issue sizes (for market caps) change rarely
                mc = scanner.download_mcap(today=today)
        except OSError:
            pass
        msg = "downloaded %d day(s)%s" % (len(got["downloaded"]), ", mcap file" if mc else "")
        if got.get("offline"):
            msg += " (offline: %s)" % got["offline"][:60]
        return msg

    def job_pre_market(self):
        broker = self.ctx.broker()
        if broker is not None:
            try:
                pending = getattr(self.ctx, "process_pending", None)
                if pending:
                    pending()
            except Exception:
                pass
        dl = self._ensure_data()   # catches yesterday's file if the evening run was missed (PC off)
        msg = self._scan_and_sync("morning")
        self._mark("pre_market")
        return dl + "; " + msg

    def job_after_close(self, force=False):
        today = self.ctx.now().date()
        msg = self._ensure_data(force)
        local = scanner.list_local()
        fresh = bool(local) and max(local) >= today
        hm = self.ctx.now().hour * 60 + self.ctx.now().minute
        if not fresh and not force and hm < 22 * 60 + 30:
            self.retry_at["after_close"] = time.time() + 1200
            return msg + "; today's file is not posted yet, retrying in 20 min"
        out = self._scan_and_sync("evening")
        if not force:
            self._mark("after_close")
        return msg + "; " + out

    def job_vcp_watchlist(self):
        """8:30 on weekdays: make sure yesterday's data is in, then build and e-mail the Minervini VCP watchlist."""
        dl = self._ensure_data()
        import vcp_watchlist
        msg = vcp_watchlist.run(log=self._log)
        self._mark("vcp_watchlist")
        return dl + "; " + msg

    # -- alerts
    def alerts_step(self, force=False):
        ctx = self.ctx
        broker = ctx.broker()
        if broker is None:
            return "not logged in"
        pk = picks_store.load()["picks"]
        codes = {}
        for p in pk:
            c = ctx.scrip(p["symbol"])
            if c:
                codes[p["symbol"]] = int(c)
        if not codes:
            return "no scrip codes"
        feed = broker.quotes(list(codes.values())) or {}
        quotes = {s: feed.get(c) for s, c in codes.items() if feed.get(c)}
        t, cap = self.cap_cache
        if time.time() - t > 300:
            try:
                cap = ctx.capital()
            except Exception:
                cap = None
            self.cap_cache = (time.time(), cap)
        sent = set(self.alert_state["sent"])
        due = alerts.evaluate(pk, quotes, sent, self.ctx.now().date(), cap, ctx.max_risk_pct, ctx.held())
        for a in due:
            rec = self.notifier.send(a["text"], a.get("link"), kind=a["kind"])
            self.alert_state["sent"][a["key"]] = rec["time"]
        if due:
            alerts.save_state(self.alert_state)
        return "%d alert(s)" % len(due)

    # -- driver
    def tick(self):
        ctx = self.ctx
        now = ctx.now()
        self.login_step()
        if now.weekday() >= 5:
            return
        hm = now.hour * 60 + now.minute
        logged = ctx.broker() is not None
        if 8 * 60 + 45 <= hm < 15 * 60 + 30 and not self._done("pre_market") and (logged or hm >= 9 * 60) and time.time() >= self.retry_at.get("pre_market", 0) and "pre_market" not in self.running:
            self._job("pre_market", self.job_pre_market)
        if 8 * 60 + 30 <= hm < 15 * 60 + 30 and not self._done("vcp_watchlist") and time.time() >= self.retry_at.get("vcp_watchlist", 0) and "vcp_watchlist" not in self.running:
            self._job("vcp_watchlist", self.job_vcp_watchlist)
        if hm >= 18 * 60 + 30 and not self._done("after_close") and time.time() >= self.retry_at.get("after_close", 0) and "after_close" not in self.running:
            self._job("after_close", self.job_after_close)
        if 9 * 60 + 15 <= hm <= 15 * 60 + 30 and logged and time.time() - self.alert_at >= float(os.getenv("ALERT_POLL_SECS", "45")):
            self.alert_at = time.time()
            self._job("alerts", self.alerts_step)

    def run_now(self, name):
        """Manual run from the dashboard. Returns False when it is already running or the name is unknown."""
        table = {"pre_market": self.job_pre_market, "scan": lambda: self._scan_and_sync("manual"),
                 "after_close": lambda: self.job_after_close(force=True), "vcp": self.job_vcp_watchlist, "alerts": lambda: self.alerts_step(force=True),
                 "summary": lambda: self.notifier.send("Test message from the Trade Desk. Alerts are working.", kind="test") and "sent"}
        fn = table.get(name)
        return bool(fn) and self._job("manual_" + name, fn)

    def loop(self):
        while True:
            try:
                self.tick()
            except Exception as e:
                self._log("scheduler error: %s" % e)
            time.sleep(15)

    def start(self):
        threading.Thread(target=self.loop, daemon=True, name="automation").start()

    def status(self):
        with self.lock:
            return {"enabled": True, "mode": getattr(self.ctx, "mode", ""), "logged_in": self.ctx.broker() is not None,
                    "auto_login": os.getenv("AUTO_LOGIN", "0") == "1", "login": dict(self.login_info),
                    "channels": self.notifier.channels(), "jobs": {k: dict(v) for k, v in self.jobs.items()},
                    "done": dict(self.state["done"]), "log": list(self.log), "recent_alerts": list(self.notifier.recent)[-15:],
                    "running": sorted(self.running), "last_scan": self.last_scan}

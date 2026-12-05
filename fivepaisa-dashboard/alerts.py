"""Alerts for the dashboard: what to watch, when to notify, and how to send it (Telegram and/or email).

evaluate() is a pure function (picks + live quotes -> alert list) so it is easy to test; Notifier does the sending.
Every alert is also appended to alerts_log.jsonl and kept in memory for the dashboard, so nothing is lost if neither
Telegram nor email is configured. Alerts never place orders: the link in each one opens the Screener with the order
ticket already filled in, and you press Confirm yourself.

Settings (.env):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID                       Telegram (create a bot with @BotFather)
  SMTP_HOST, SMTP_PORT=587, SMTP_USER, SMTP_PASSWORD, ALERT_EMAIL_TO, ALERT_EMAIL_FROM   email
  DASHBOARD_URL=http://127.0.0.1:5000                        base of the links inside alerts
"""
import datetime as dt
import json
import os
import smtplib
import threading
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

BASE = Path(__file__).parent
STATE_PATH = BASE / "alerts_state.json"
LOG_PATH = BASE / "alerts_log.jsonl"


def fmt(x):
    return "{:,.2f}".format(float(x)).rstrip("0").rstrip(".")


def auto_risk_pct(p, max_risk=1.0):
    """Same rule as the order ticket: 1%, or 0.5% for micro/nano caps or a stop tighter than one ATR; never above max_risk."""
    risk = 1.0
    per_share = p["entry"] - p["stop"]
    if p.get("cap") in ("Micro", "Nano") or (p.get("atr") and per_share < p["atr"]):
        risk = 0.5
    return min(risk, float(max_risk))


def _qty(p, plan, capital, max_risk):
    if not capital or plan["entry"] <= plan["stop"]:
        return None
    q = dict(p, entry=plan["entry"], stop=plan["stop"])
    pct = auto_risk_pct(q, max_risk)
    return int(capital * pct / 100.0 // (plan["entry"] - plan["stop"])), pct


def ticket_link(symbol, plan, host=None):
    return "%s/#/screener/%s/%s" % ((host or os.getenv("DASHBOARD_URL", "http://127.0.0.1:5000")).rstrip("/"), symbol, plan)


def evaluate(picks, quotes, sent=None, today=None, capital=None, max_risk=1.0, held=(), host=None):
    """Alerts due right now. `sent` = set of keys already sent today (alerts fire once per day per kind)."""
    sent = sent if sent is not None else set()
    today = str(today or dt.date.today())
    held = {h.upper() for h in held}
    out = []

    def add(sym, kind, text, link=None):
        key = "%s|%s|%s" % (today, sym, kind)
        if key not in sent:
            out.append({"key": key, "symbol": sym, "kind": kind, "text": text, "link": link})

    for p in picks:
        sym = p["symbol"]
        q = quotes.get(sym) or {}
        ltp = q.get("ltp")
        if not ltp:
            continue
        ltp = float(ltp)
        plans = p.get("plans") or {}
        bo = plans.get("breakout") or {"entry": p["entry"], "stop": p["stop"], "t1": p["t1"], "t2": p["t2"]}
        pb = plans.get("pullback")
        triggered = p.get("status") == "Triggered" or sym.upper() in held

        def sized(plan):
            r = _qty(p, plan, capital, max_risk)
            return " Qty %d at %s%% risk." % (r[0], fmt(r[1])) if r and r[0] > 0 else ""

        if not triggered:
            if bo["entry"] * 0.995 <= ltp < bo["entry"]:
                add(sym, "near_entry", "%s is within 0.5%% of its breakout entry: LTP %s, trigger %s." % (sym, fmt(ltp), fmt(bo["entry"])))
            if ltp >= bo["entry"]:
                over = (ltp / bo["entry"] - 1) * 100
                note = " It is already %.1f%% above the trigger, so check the chase risk." % over if over > 1.5 else ""
                add(sym, "entry", "%s crossed its breakout entry %s (LTP %s). Stop %s, T1 %s, T2 %s.%s%s" % (
                    sym, fmt(bo["entry"]), fmt(ltp), fmt(bo["stop"]), fmt(bo["t1"]), fmt(bo["t2"]), sized(bo), note),
                    ticket_link(sym, "breakout", host))
            if pb and pb["stop"] < ltp <= pb["entry"] * 1.002 and ltp < bo["entry"]:
                add(sym, "pullback", "%s is at its pullback entry %s (LTP %s). Stop %s, T1 %s.%s" % (
                    sym, fmt(pb["entry"]), fmt(ltp), fmt(pb["stop"]), fmt(pb["t1"]), sized(pb)), ticket_link(sym, "pullback", host))
        else:
            if ltp <= p["stop"]:
                add(sym, "stop", "%s hit its stop: LTP %s, stop %s. Check that the stop-loss order at the broker has triggered." % (sym, fmt(ltp), fmt(p["stop"])))
            if ltp >= p["t2"]:
                add(sym, "t2", "%s reached T2 %s (LTP %s)." % (sym, fmt(p["t2"]), fmt(ltp)))
            elif ltp >= p["t1"]:
                add(sym, "t1", "%s reached T1 %s (LTP %s). Consider booking part and trailing the rest." % (sym, fmt(p["t1"]), fmt(ltp)))
        ucl, lcl = q.get("ucl"), q.get("lcl")
        if ucl and ltp >= float(ucl) * 0.99:
            add(sym, "circuit_up", "%s is within 1%% of its upper circuit %s (LTP %s). You may not be able to buy." % (sym, fmt(ucl), fmt(ltp)))
        if lcl and ltp <= float(lcl) * 1.01:
            add(sym, "circuit_down", "%s is within 1%% of its lower circuit %s (LTP %s). You may not be able to sell." % (sym, fmt(lcl), fmt(ltp)))
    return out


def template_alerts(picks_scan, prev, min_rs=70, today=None):
    """Alert when a pick stops passing the trend template (or RS falls below min_rs). `prev` = {symbol: failed list} from
    the last run; only a change from passing/unknown to failing is reported. Returns (alerts, new_prev)."""
    today = str(today or dt.date.today())
    out, new_prev = [], dict(prev or {})
    for sym, info in (picks_scan or {}).items():
        if "failed" not in info:
            continue
        failed = list(info["failed"])
        rs = (info.get("rs") or {}).get("value")
        if rs is not None and rs < min_rs:
            failed.append("RS %d < %d" % (rs, min_rs))
        was = (prev or {}).get(sym)
        if failed and not was:
            out.append({"key": "%s|%s|template" % (today, sym), "symbol": sym, "kind": "template",
                        "text": "%s dropped out of the Minervini template: %s." % (sym, ", ".join(failed)), "link": None})
        new_prev[sym] = failed
    return out, new_prev


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"sent": {}, "tpl": {}}


def save_state(st, keep_days=3):
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    st["sent"] = {k: v for k, v in st.get("sent", {}).items() if k.split("|", 1)[0] >= cutoff}
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


class Notifier:
    """Sends a message to Telegram and/or email, logs it, and remembers the last 50 for the dashboard."""

    def __init__(self):
        self.recent = []
        self._lock = threading.Lock()

    @staticmethod
    def channels():
        ch = []
        if os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
            ch.append("telegram")
        if os.getenv("SMTP_HOST") and os.getenv("ALERT_EMAIL_TO"):
            ch.append("email")
        return ch

    def _telegram(self, text):
        url = "https://api.telegram.org/bot%s/sendMessage" % os.environ["TELEGRAM_BOT_TOKEN"]
        data = urllib.parse.urlencode({"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text[:4000],
                                       "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15).read()

    def _email(self, subject, text):
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = os.getenv("ALERT_EMAIL_FROM") or os.getenv("SMTP_USER") or os.environ["ALERT_EMAIL_TO"]
        msg["To"] = os.environ["ALERT_EMAIL_TO"]
        msg.set_content(text)
        port = int(os.getenv("SMTP_PORT", "587"))
        cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
        with cls(os.environ["SMTP_HOST"], port, timeout=20) as s:
            if port != 465:
                s.starttls()
            if os.getenv("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.getenv("SMTP_PASSWORD", ""))
            s.send_message(msg)

    def send(self, text, link=None, subject=None, kind="alert"):
        body = text + ("\nOpen the ticket: %s" % link if link else "")
        sent, errors = [], {}
        for ch in self.channels():
            try:
                if ch == "telegram":
                    self._telegram(body)
                else:
                    self._email(subject or text.split("\n", 1)[0][:90], body)
                sent.append(ch)
            except Exception as e:   # never include the URL: it contains the bot token
                errors[ch] = type(e).__name__ + ": " + str(e).replace(os.getenv("TELEGRAM_BOT_TOKEN", "\x00"), "***")[:120]
        rec = {"time": dt.datetime.now().isoformat(timespec="seconds"), "kind": kind, "text": text, "link": link,
               "sent": sent, "errors": errors}
        with self._lock:
            self.recent = (self.recent + [rec])[-50:]
            try:
                with LOG_PATH.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return rec


def morning_summary(scan, report, margin=None, held=0):
    """Plain-text daily summary from the scan result and the sync report."""
    lines = ["Trade Desk summary, data as of %s" % (scan or {}).get("asof", "n/a")]
    new = report.get("added", [])
    dropped = report.get("dropped", [])
    lines.append("%d new qualifier(s): %s" % (len(new), ", ".join("%s (%s)" % (x["symbol"], x.get("cap")) for x in new) or "none"))
    lines.append("%d dropped: %s" % (len(dropped), "; ".join("%s (%s)" % (x["symbol"], x["reason"]) for x in dropped) or "none"))
    flagged = report.get("flagged", [])
    if flagged:
        lines.append("Manual picks failing the template: " + "; ".join("%s (%s)" % (x["symbol"], ", ".join(x["failed"])) for x in flagged))
    if scan and scan.get("passers"):
        lines.append("Passers: " + ", ".join("%s %d" % (k, v) for k, v in scan["passers"].items()))
    if margin is not None:
        lines.append("Available margin: Rs %s" % "{:,.0f}".format(margin))
    return "\n".join(lines)

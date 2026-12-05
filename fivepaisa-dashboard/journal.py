"""Auto journal: every trade event is appended to a daily Obsidian note.

Writes <vault>/<JOURNAL_DIR>/YYYY-MM-DD.md (default folder "Trade Journal"). Never raises, never blocks a trade.
Env: OBSIDIAN_VAULT (vault root, must already exist), JOURNAL_DIR, JOURNAL=off to disable.
"""
import datetime as dt
import os
import re
import threading
from pathlib import Path

DEFAULT_VAULT = r"C:\Users\shakt\OneDrive\Desktop\sepa-screener-extension\GrowthStockAlpha"
_lock = threading.Lock()
_state = {"last_error": "", "last_path": "", "written": 0}


def vault():
    return Path(os.getenv("OBSIDIAN_VAULT", "").strip() or DEFAULT_VAULT)


def enabled():
    return os.getenv("JOURNAL", "on").strip().lower() != "off"


def _now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))


def status():
    v = vault()
    return {"enabled": enabled(), "vault": str(v), "vault_exists": v.is_dir(),
            "folder": os.getenv("JOURNAL_DIR", "Trade Journal"), **_state}


def entry(source, symbol, text, mode="", when=None):
    """Append one line to today's note. Returns the path written or None."""
    if not enabled():
        return None
    try:
        v = vault()
        if not v.is_dir():
            _state["last_error"] = "Vault folder not found: %s (set OBSIDIAN_VAULT in .env)" % v
            return None
        when = when or _now()
        d = v / os.getenv("JOURNAL_DIR", "Trade Journal")
        p = d / (when.strftime("%Y-%m-%d") + ".md")
        sym = re.sub(r"[^A-Za-z0-9&_-]", "", str(symbol or ""))
        tag = " #dry-run" if "DRY" in (mode or "").upper() or str(text).upper().startswith("DRY") else ""
        target = sym + "-SEPA|" + sym if sym and (v / (sym + "-SEPA.md")).exists() else sym  # link to your existing SYMBOL-SEPA note
        line = "- %s %s%s %s%s" % (when.strftime("%H:%M"), "[[%s]] " % target if sym else "", "(%s)" % source, " ".join(str(text).split()), tag)
        with _lock:
            d.mkdir(parents=True, exist_ok=True)
            old = p.read_text(encoding="utf-8") if p.exists() else ""
            if line in old.splitlines():
                return str(p)
            if not old:
                old = "---\ndate: %s\ntags: [trade-journal]\n---\n# Trade journal %s\n\n" % (when.strftime("%Y-%m-%d"), when.strftime("%d %b %Y"))
            p.write_text(old.rstrip("\n") + "\n" + line + "\n", encoding="utf-8")
            _link_daily(v, os.getenv("JOURNAL_DIR", "Trade Journal"), when.strftime("%Y-%m-%d"), p)
        _state.update(last_error="", last_path=str(p), written=_state["written"] + 1)
        return str(p)
    except Exception as e:  # journalling must never break trading
        _state["last_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
        return None


def _link_daily(v, jdir, day, jpath):
    """Two-way link between the day's journal and the vault's Daily note. Path-qualified links, because both notes are named YYYY-MM-DD."""
    daily = v / os.getenv("DAILY_DIR", "Daily") / (day + ".md")
    dlink, jlink = "[[%s/%s|Daily note]]" % (daily.parent.name, day), "[[%s/%s|Trade journal]]" % (jdir, day)
    t = jpath.read_text(encoding="utf-8")
    if "Daily note]]" not in t:
        head = "# Trade journal"
        i = t.find("\n", t.find(head)) if head in t else -1
        t = (t[:i + 1] + "\n" + dlink + "\n" + t[i + 1:]) if i >= 0 else dlink + "\n" + t
        jpath.write_text(t, encoding="utf-8")
    if daily.exists():
        d = daily.read_text(encoding="utf-8")
    else:
        daily.parent.mkdir(parents=True, exist_ok=True)
        d = "---\ntype: daily-note\ndate: %s\ntags:\n  - growth-stock-alpha\n  - daily\n---\n\n# %s\n" % (day, day)
    if "Trade journal]]" not in d:
        daily.write_text(d.rstrip("\n") + "\n\n- Journal: " + jlink + "\n", encoding="utf-8")


def from_trade_step(t, msg, level):
    p = (t or {}).get("params") or {}
    if level == "info" and not str(msg).startswith("DRY-RUN"):
        return None
    mode = (t or {}).get("mode") or p.get("mode") or ""
    return entry("trade " + str((t or {}).get("tag", "")), p.get("symbol", ""), msg, mode=str(mode) + (" DRY" if (t or {}).get("status") == "DRY_RUN" else ""))


def from_signal(source, e):
    """For the dry-run engines and one-click futures: e is the log record."""
    sym = e.get("symbol", "")
    bits = []
    for k, lab in (("side", ""), ("lots", "lots"), ("limit", "limit"), ("ltp", "ltp"), ("stop", "stop"), ("t1", "T1"), ("t2", "T2")):
        if e.get(k) not in (None, ""):
            bits.append(("%s %s" % (lab, e[k])).strip())
    what = {"would_buy": "Signal: would buy", }.get(e.get("kind"), "Order")
    note = e.get("result") or e.get("why") or ""
    return entry(source, sym, "%s %s. %s" % (what, ", ".join(bits), note), mode="DRY" if not e.get("sent") and e.get("sent") is not None else e.get("mode", ""))


_PRICE = re.compile(r"(\d[\d,]*\.\d+)")


def close_summary(t, msg):
    """One summary line when a trade closes: entry, exit, qty, approximate P&L. Exit is the stop level for stop-outs
    and the target price for target exits; square-offs have no price in the log, so only the reason is written."""
    try:
        m = str(msg)
        p = (t or {}).get("params") or {}
        if m.startswith("Stop-loss executed"):
            reason, exit_ = "Stopped out", p.get("stop")
        elif m.startswith("DRY-RUN: price") and "hit the stop" in m:
            reason, exit_ = "Dry-run stop hit", p.get("stop")
        elif m.startswith("Position closed ("):
            reason = m[len("Position closed ("):].rstrip(".)")
            mm = _PRICE.search(reason)
            exit_ = float(mm.group(1).replace(",", "")) if mm else None
        else:
            return None
        entry_, qty = p.get("entry"), p.get("qty")
        txt = "CLOSED - %s." % reason
        if exit_ and entry_ and qty:
            pnl = (exit_ - entry_) * qty
            txt += " Entry %.2f, exit %.2f, qty %d, approx P&L Rs%+.0f (%+.1f%%). Exit price is the stop/target level, not the actual fill; after a partial sale qty is the remaining part." % (
                entry_, exit_, qty, pnl, (exit_ / entry_ - 1) * 100)
        mode = (t or {}).get("mode") or p.get("mode") or ""
        return entry("trade " + str((t or {}).get("tag", "")), p.get("symbol", ""), txt, mode=str(mode) + (" DRY" if (t or {}).get("status", "").startswith("DRY") else ""))
    except Exception:
        return None

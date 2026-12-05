"""Daily watchlist of Minervini VCP (volatility contraction pattern) setups, e-mailed every weekday at 8:30.

What it does
  1. Reads the local bhavcopy files (same data and filters as the evening scan: price, turnover, RS rating, cap bucket).
  2. Keeps only stocks that pass the full Trend Template (Stage 2).
  3. Runs patterns.vcp on each: 2-4 pullbacks, each shallower than the last, ending tight, with a pivot, stop and target.
  4. Ranks them and takes the best few per cap bucket (Large, Mid, Small, Micro, Nano), then e-mails the list.

Ranking, best first
  A  breakout in the last 5 days on 1.5x+ volume
  B  still forming, within 3% of the pivot (the buy-point watchlist)
  C  still forming, further from the pivot
  D  breakout on weak volume (Minervini wants volume to confirm)
Ties go to the higher RS rating.

IPOs: a VCP needs a 200-day average, so a stock listed under ~10 months ago cannot be checked. They are listed as a note only.

Settings in .env (all optional)
  VCP_PER_BUCKET=2    stocks per cap bucket
  VCP_MIN_RS=         minimum RS rating (default: SCAN_MIN_RS, 70)
  VCP_EMAIL=on        off = build the list and save vcp_watchlist.json but send nothing
E-mail goes through the same SMTP_* / EMAIL_TO settings as notifier.py (Telegram too, if configured).

Run by hand:  python vcp_watchlist.py            (builds, saves, sends)
              python vcp_watchlist.py --no-send  (builds and prints only)
"""
import datetime as dt
import html
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

import notifier
import patterns
import plan_levels
import scanner

OUT = Path(__file__).with_name("vcp_watchlist.json")
BUCKETS = ("Large", "Mid", "Small", "Micro", "Nano")


def _rank(x):
    """Lower sorts first."""
    if x["state"] == "breakout":
        tier = 0 if x["vol_ok"] else 3
    else:
        tier = 1 if x["dist_pct"] <= 3 else 2
    return (tier, x["dist_pct"] if tier in (1, 2) else 0, -(x["rs"] or 0))


def build(per_bucket=None, folder=None, log=print):
    """Returns {"asof", "universe", "checked", "found", "buckets": {cap: [setup, ...]}, "ipo_note"}."""
    c = scanner.cfg()
    per_bucket = int(per_bucket or os.getenv("VCP_PER_BUCKET", "2") or 2)
    min_rs = float(os.getenv("VCP_MIN_RS") or c["min_rs"])
    folder = Path(folder or scanner.data_dir())
    ds = scanner.load_dataset(folder)
    dates = ds["dates"]
    res = {"asof": dates[-1].isoformat() if dates else None, "universe": 0, "checked": 0, "found": 0,
           "buckets": {k: [] for k in BUCKETS}, "per_bucket": per_bucket, "min_rs": min_rs, "ipo_note": ""}
    if len(dates) < c["min_days"]:
        res["error"] = "Only %d trading days of data; a VCP needs about %d. Download more bhavcopy days first." % (len(dates), c["min_days"])
        return res
    latest = len(dates) - 1
    active = {s: a for s, a in ds["sym"].items() if a["i"][-1] == latest}
    res["universe"] = len(active)
    rets = {s: scanner.returns(a["c"]) for s, a in active.items()
            if len(a["c"]) > 63 and sum(a["t"][-20:]) / min(20, len(a["t"])) >= c["rs_min_turnover"]}
    rs = scanner.rs_ratings(rets) if len(rets) >= 100 else {}
    sizes = scanner.load_issue_sizes(folder)
    mcaps = {s: active[s]["c"][-1] * sizes[s] for s in active if s in sizes}
    cap = scanner.cap_buckets(mcaps, c["ranks"]) if mcaps else {}
    ipos = 0
    for sym, a in active.items():
        if a["c"][-1] < c["min_price"] or sum(a["t"][-20:]) / min(20, len(a["t"])) < c["min_turnover"]:
            continue
        r = rs.get(sym)
        if not r or r["value"] < min_rs or not cap.get(sym):
            continue
        if len(a["c"]) < 200:
            ipos += 1
            continue
        try:
            bars = scanner.bars_of(ds, sym, 320)
            m = plan_levels.indicators(bars[-300:])
            chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"], m["sma200"], m["sma200_prev"])
        except plan_levels.PlanError:
            continue
        if not all(chk.values()):
            continue
        res["checked"] += 1
        try:
            found = patterns.detect(bars, fns=(patterns.vcp,), extras=False)["patterns"]
        except Exception as e:  # one bad symbol must not stop the list
            log("vcp %s: %s" % (sym, e))
            continue
        for p in found:
            if p["id"] != "vcp" or p["state"] not in ("breakout", "forming"):
                continue
            close = m["close"]
            res["found"] += 1
            res["buckets"][cap[sym]].append({
                "symbol": sym, "name": ds["names"].get(sym, sym), "cap": cap[sym], "close": round(close, 2),
                "state": p["state"], "pivot": p["trigger"], "stop": p["stop"], "target": p["target"],
                "dist_pct": round((p["trigger"] / close - 1) * 100, 1),   # >0 below the pivot, <0 above it
                "risk_pct": round((p["trigger"] - p["stop"]) / p["trigger"] * 100, 1),
                "rs": r["value"], "contractions": p.get("contractions", []), "vol_dry": p.get("vol_dry", False),
                "vol_x": p.get("vol_x"), "vol_ok": bool(p.get("vol_ok")), "days_above": p.get("days_above", 0),
                "dist_high_pct": round((close / m["hi52"] - 1) * 100, 1)})
    for k in BUCKETS:
        res["buckets"][k].sort(key=_rank)
        res["buckets"][k] = res["buckets"][k][:per_bucket]
    if ipos:
        res["ipo_note"] = "%d recent listing(s) with strong RS are too new for a VCP check (needs 200 trading days); use the Trend Template IPO list on the dashboard." % ipos
    return res


# ----------------------------------------------------------------------------- rendering
def _status(x):
    if x["state"] == "breakout":
        return "BREAKOUT day %d%s" % (x["days_above"] or 1, " on %.1fx vol" % x["vol_x"] if x.get("vol_x") else "") + ("" if x["vol_ok"] else " (weak volume)")
    return "%.1f%% below pivot" % x["dist_pct"]


def render_text(res):
    n = sum(len(v) for v in res["buckets"].values())
    lines = ["VCP watchlist for %s: %d setup(s) from %d Stage 2 stocks checked (RS >= %d)" % (res["asof"], n, res["checked"], res["min_rs"]), ""]
    if res.get("error"):
        return res["error"]
    for k in BUCKETS:
        lines.append("%s cap" % k.upper())
        rows = res["buckets"][k]
        if not rows:
            lines.append("  none today")
        for x in rows:
            lines += ["  %s  (RS %d)  close %.2f  %s" % (x["symbol"], x["rs"], x["close"], _status(x)),
                      "    Buy above %.2f | Stop %.2f (risk %.1f%%) | Target %.2f" % (x["pivot"], x["stop"], x["risk_pct"], x["target"]),
                      "    Contractions %s | volume %s" % (" > ".join("%g%%" % d for d in x["contractions"]), "drying up" if x["vol_dry"] else "not dry yet")]
        lines.append("")
    if res.get("ipo_note"):
        lines += ["IPO: " + res["ipo_note"], ""]
    lines.append("Buy only on a break of the pivot with volume at least 1.5x the 50-day average. A screen, not a signal: check the chart first.")
    return "\n".join(lines)


def render_html(res):
    if res.get("error"):
        return "<p>%s</p>" % html.escape(res["error"])
    n = sum(len(v) for v in res["buckets"].values())
    th = "style='text-align:left;padding:6px 8px;background:#1f2937;color:#fff;font-size:12px'"
    td = "style='padding:6px 8px;border-bottom:1px solid #e5e7eb;font-size:13px'"
    out = ["<div style='font-family:Segoe UI,Arial,sans-serif;max-width:760px'>",
           "<h2 style='margin:0 0 4px'>VCP watchlist &ndash; %s</h2>" % html.escape(str(res["asof"])),
           "<p style='color:#555;margin:0 0 12px'>%d setup(s) from %d Stage 2 stocks checked (RS &ge; %d)</p>" % (n, res["checked"], res["min_rs"])]
    for k in BUCKETS:
        out.append("<h3 style='margin:16px 0 4px'>%s cap</h3>" % k)
        rows = res["buckets"][k]
        if not rows:
            out.append("<p style='color:#777;margin:0'>No VCP today.</p>")
            continue
        out.append("<table style='border-collapse:collapse;width:100%'><tr>" + "".join("<th %s>%s</th>" % (th, h) for h in (
            "Stock", "RS", "Close", "Status", "Buy above", "Stop (risk)", "Target", "Contractions")) + "</tr>")
        for x in rows:
            hot = x["state"] == "breakout" and x["vol_ok"]
            col = "#047857" if hot else ("#b45309" if x["state"] == "breakout" else "#111")
            out.append("<tr><td %s><b>%s</b><br><span style='color:#777;font-size:11px'>%s</span></td><td %s>%d</td><td %s>%.2f</td>"
                       "<td %s style='color:%s'>%s</td><td %s><b>%.2f</b></td><td %s>%.2f (%.1f%%)</td><td %s>%.2f</td><td %s>%s<br>"
                       "<span style='color:#777;font-size:11px'>volume %s</span></td></tr>" % (
                           td, html.escape(x["symbol"]), html.escape(x["name"][:34]), td, x["rs"], td, x["close"],
                           td.replace("'>", ";color:%s'>" % col, 1) if False else td, col, html.escape(_status(x)),
                           td, x["pivot"], td, x["stop"], x["risk_pct"], td, x["target"], td,
                           " &gt; ".join("%g%%" % d for d in x["contractions"]), "drying up" if x["vol_dry"] else "not dry yet"))
        out.append("</table>")
    if res.get("ipo_note"):
        out.append("<p style='margin:16px 0 0'><b>IPO:</b> %s</p>" % html.escape(res["ipo_note"]))
    out.append("<p style='color:#777;font-size:12px;margin-top:16px'>Buy only on a break of the pivot with volume at least 1.5&times; the "
               "50-day average. A screen, not a signal: check the chart before trading.</p></div>")
    return "".join(out)


# ----------------------------------------------------------------------------- sending
def _smtp(subject, text, body_html):
    msg = EmailMessage()
    msg["Subject"] = subject[:150]
    msg["From"] = notifier._env("EMAIL_FROM") or notifier._env("SMTP_USER") or notifier._to().split(",")[0].strip()
    msg["To"] = ", ".join(a.strip() for a in notifier._to().split(",") if a.strip())
    msg.set_content(text)
    msg.add_alternative(body_html, subtype="html")
    host, port = notifier._env("SMTP_HOST"), int(notifier._env("SMTP_PORT", "587") or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(host, port, timeout=30, context=ctx)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        s.starttls(context=ctx)
    with s:
        if notifier._env("SMTP_USER"):
            s.login(notifier._env("SMTP_USER"), notifier._env("SMTP_PASSWORD"))
        s.send_message(msg)


def send(res):
    """E-mail (and Telegram, when configured). Returns {channel: 'ok' or error text}."""
    out = {}
    if notifier._env("VCP_EMAIL", "on").lower() in ("0", "off", "no", "false"):
        return {"email": "off (VCP_EMAIL=off)"}
    n = sum(len(v) for v in res["buckets"].values())
    hot = sum(1 for v in res["buckets"].values() for x in v if x["state"] == "breakout" and x["vol_ok"])
    subject = "VCP watchlist %s: %d setup(s)%s" % (dt.date.fromisoformat(res["asof"]).strftime("%d %b") if res.get("asof") else "", n,
                                                  ", %d breakout(s)" % hot if hot else "")
    text = render_text(res)
    for ch in notifier.channels():
        try:
            if ch == "telegram":
                notifier._telegram(subject + "\n" + text)
            else:
                _smtp(subject, text, render_html(res))
            out[ch] = "ok"
        except Exception as e:
            out[ch] = "%s: %s" % (type(e).__name__, str(e)[:120])
    return out or {"none": "no e-mail or Telegram configured in .env"}


def run(send_it=True, log=print):
    """Build, save to vcp_watchlist.json, send. Returns a one-line summary (used by the scheduler log)."""
    res = build(log=log)
    res["ran_at"] = dt.datetime.now().isoformat(timespec="seconds")
    try:
        OUT.write_text(json.dumps(res, indent=1), encoding="utf-8")
    except OSError:
        pass
    n = sum(len(v) for v in res["buckets"].values())
    sent = send(res) if send_it and not res.get("error") else {}
    return "VCP watchlist: %d setup(s) from %d checked, sent %s" % (n, res["checked"], sent or "nothing")


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).with_name(".env"))
    except ImportError:
        pass
    do_send = "--no-send" not in sys.argv
    r = build()
    print(render_text(r))
    if do_send and not r.get("error"):
        try:
            OUT.write_text(json.dumps(r, indent=1), encoding="utf-8")
        except OSError:
            pass
        print("\nSending:", send(r))

"""Minervini scan limited to F&O stocks and metal stocks (read only, uses local bhavcopy).

The F&O list is read from fno_stocks.txt; the metal list is the constant below ."""
import datetime
import json
import re
import threading
import time
from pathlib import Path
import scanner
import plan_levels

FNO_FILE = Path(__file__).with_name("fno_stocks.txt")
_FALLBACK = """LAURUSLABS DIVISLAB AUROPHARMA GLENMARK ICICIBANK TECHM COFORGE DLF TVSMOTOR ZYDUSLIFE""".split()


def load_fno(today=None):
    """Stock list from fno_stocks.txt (comma separated). An entry marked "(dropped from 25 Nov)"
    is left out once that date has arrived. Index lines and lines with ':' or sentences are ignored."""
    try:
        txt = FNO_FILE.read_text(encoding="utf-8")
    except OSError:
        return list(_FALLBACK)
    today = today or datetime.date.today()
    year = (re.search(r"\b(20\d\d)\b", txt) or [None, today.year])[1]
    out = []
    for line in txt.splitlines():
        head = line.split(":")[-1] if line.startswith("Added from") else line
        if line.startswith(("NSE F&O", "Lot sizes", "Index options")) or "," not in head:
            continue
        for part in head.split(","):
            m = re.match(r"\s*([A-Z0-9&\-]+)\s*(?:\(dropped from (\d+) (\w+)\))?\s*$", part)
            if not m:
                continue
            if m.group(2):
                try:
                    d = datetime.datetime.strptime("%s %s %s" % (m.group(2), m.group(3), year), "%d %b %Y").date()
                    if d <= today:
                        continue
                except ValueError:
                    pass
            out.append(m.group(1))
    return list(dict.fromkeys(out)) or list(_FALLBACK)


METALS = """HINDALCO VEDL TATASTEEL JSWSTEEL NMDC HINDZINC NATIONALUM SAIL JINDALSTEL HINDCOPPER APLAPOLLO LLOYDSME
JSL WELCORP MOIL COALINDIA""".split()

_cache = {"t": 0, "v": None}
STATE_FILE = Path(__file__).with_name("fno_seen.json")
_lock = threading.Lock()


def _track(out, nse_list):
    """Compare this scan with the last one saved. Returns (new passers, stocks newly added to the F&O list).
    The very first run only records what is there, so you are not flooded with 40 alerts."""
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = None
    seeded = st is not None
    st = st or {"passers": {}, "list": []}
    now = {r["symbol"] for r in out["fno_pass"]}
    first = dict(st.get("passers") or {})
    new = [r["symbol"] for r in out["fno_pass"] if r["symbol"] not in first]
    for sym in new:
        first[sym] = out["asof"] if seeded else "start"
    for sym in list(first):
        if sym not in now:
            del first[sym]  # left the list: if it passes again later that counts as an addition again
    old_list = set(st.get("list") or [])
    new_list = [x for x in nse_list if x not in old_list] if seeded and old_list else []
    try:
        STATE_FILE.write_text(json.dumps({"passers": first, "list": sorted(nse_list), "asof": out["asof"]}), encoding="utf-8")
    except OSError:
        pass
    for r in out["fno_pass"]:
        r["first_seen"] = first.get(r["symbol"])
    return (new if seeded else []), new_list


def _autoadd(out, new):
    """Queue each newly passing stock for the Screener. The dashboard then checks it with the same Minervini
    trend template as the Add-stock box and adds it with levels only if it qualifies (it needs a 5paisa login)."""
    import os
    if os.getenv("FNO_AUTOADD", "1") != "1" or not new:
        return []
    done = []
    try:
        import picks_store
    except Exception:
        return done
    by = {r["symbol"]: r for r in out["fno_pass"]}
    for sym in new:
        try:
            picks_store.queue_stock(sym, cap=by.get(sym, {}).get("cap") or "Large", mode="Swing",
                                    fno_auto=os.getenv("FNO_AUTOTRADE", "1") == "1")
            done.append(sym)
        except Exception:
            pass  # already a pick, or bad symbol
    return done


def _alert(out, new, new_list):
    if not (new or new_list):
        return
    by = {r["symbol"]: r for r in out["fno_pass"]}
    lines = []
    for sym in new:
        r = by.get(sym, {})
        lines.append("%s (%s) RS %s, close %s%s" % (sym, r.get("ex", "NSE"), r.get("rs"), r.get("close"),
                     ", entry %s stop %s" % (r.get("entry"), r.get("stop")) if r.get("entry") else ""))
    if new_list:
        lines.append("Added to your F&O list: " + ", ".join(new_list))
    try:
        import notifier
        head = "F&O scan: %d new stock%s" % (len(new), "" if len(new) == 1 else "s") if new else "F&O list updated"
        notifier.notify(head, "Data to %s\n%s\nQueued for the Screener." % (out["asof"], "\n".join(lines)))
    except Exception:
        pass


def _row(ds, s, rs):
    a = ds["sym"].get(s)
    if not a or len(a["c"]) < 200:
        return None
    try:
        m = plan_levels.indicators(scanner.bars_of(ds, s, 300))
        chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"],
                                         m["sma200"], m["sma200_prev"])
    except Exception:
        return None
    r = rs.get(s)
    lv = {}
    if all(chk.values()):
        try:
            b = plan_levels.plan_from_metrics(m["close"], m["hi52"], m["lo52"], m["atr"], m["sma50"], "Swing")["breakout"]
            lv = {"entry": b["entry"], "stop": b["stop"], "t1": b["t1"], "t2": b["t2"]}
        except Exception:
            lv = {}
    return {**lv, "symbol": s, "pass": all(chk.values()), "failed": [k for k, v in chk.items() if not v],
            "rs": r["value"] if r else None, "close": round(m["close"], 2),
            "off_high_pct": round((m["close"] / m["hi52"] - 1) * 100, 1),
            "turnover_cr": round(sum(a["t"][-20:]) / min(20, len(a["t"])) / 1e7, 1), "_m": m}


def scan(force=False):
    with _lock:
        return _scan(force)


def _scan(force):
    if not force and _cache["v"] and time.time() - _cache["t"] < 600:
        return _cache["v"]
    c = scanner.cfg()
    ds = scanner.load_dataset()
    latest = len(ds["dates"]) - 1
    active = {s: a for s, a in ds["sym"].items() if a["i"][-1] == latest}
    rets = {s: scanner.returns(a["c"]) for s, a in active.items()
            if len(a["c"]) > 63 and sum(a["t"][-20:]) / min(20, len(a["t"])) >= c["rs_min_turnover"]}
    rs = scanner.rs_ratings(rets)
    nse = load_fno()
    try:
        import bse_fo
        bse = set((bse_fo.summary().get("symbols") or {}))
    except Exception:
        bse = set()
    fno = []
    for s_ in dict.fromkeys(nse + sorted(bse)):
        r = _row(ds, s_, rs)
        if r:
            r["ex"] = "NSE+BSE" if s_ in bse and s_ in nse else ("BSE" if s_ in bse else "NSE")
            fno.append(r)
    met = [r for r in (_row(ds, s, rs) for s in dict.fromkeys(METALS)) if r]
    min_rs = c.get("rs_min", 70)
    ok = sorted((r for r in fno if r["pass"] and (r["rs"] or 0) >= min_rs), key=lambda r: -(r["rs"] or 0))
    plan = None
    if ok:
        top = ok[0]
        m = top["_m"]
        plan = {"symbol": top["symbol"], **plan_levels.plan_from_metrics(
            m["close"], m["hi52"], m["lo52"], m["atr"], m["sma50"], "Swing")}
    for r in fno + met:
        r.pop("_m", None)
    out = {"asof": str(ds["dates"][-1]), "min_rs": min_rs, "pick": plan, "fno_pass": ok,
           "fno_fail": [r for r in fno if r not in ok], "metals": met}
    try:  # market-cap bucket of each passer, from the same rank rule the full scan uses
        sizes = scanner.load_issue_sizes()
        mc = {x: active[x]["c"][-1] * sizes[x] for x in active if x in sizes}
        caps = scanner.cap_buckets(mc, c["ranks"]) if mc else {}
    except Exception:
        caps = {}
    for r in out["fno_pass"]:
        r["cap"] = caps.get(r["symbol"])
    new, new_list = _track(out, nse)
    out["new"], out["new_list"] = new, new_list
    _alert(out, new, new_list)
    out["queued"] = _autoadd(out, new)
    _cache.update(t=time.time(), v=out)
    return out


def watch(interval=1800):
    """Background loop: rescans when the bhavcopy folder changes (or every few hours) so additions are alerted
    even when no page is open. Read only."""
    def newest():
        try:
            return max((p.stat().st_mtime for p in scanner.data_dir().iterdir()), default=0)
        except Exception:
            return 0

    def loop():
        last, ran = None, 0.0
        while True:
            try:
                m = newest()
                if m != last or time.time() - ran > 6 * 3600:
                    scan(force=True)
                    last, ran = m, time.time()
            except Exception as e:
                print("[fno_watch] %s" % e)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="fno_watch").start()

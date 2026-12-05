"""Watches for recent listings (IPOs) that meet the same IPO criteria as the daily scan and adds each new one to
the Screener, with levels, as soon as it appears. Read only on the market data; it only writes picks.json through
picks_store (the same calls the daily auto-scan uses). Not used by, and does not change, the Minervini scan."""
import json
import os
import threading
import time
from pathlib import Path

import picks_store
import plan_levels
import scanner

STATE_FILE = Path(__file__).with_name("new_listings_seen.json")


def find():
    """Every recent listing that passes today, in the same way scanner.scan() decides it (not cut to a shortlist)."""
    c = scanner.cfg()
    ds = scanner.load_dataset()
    dates = ds["dates"]
    latest = len(dates) - 1
    active = {s: a for s, a in ds["sym"].items() if a["i"][-1] == latest}
    sizes = scanner.load_issue_sizes()
    mcaps = {s: active[s]["c"][-1] * sizes[s] for s in active if s in sizes}
    cap = scanner.cap_buckets(mcaps, c["ranks"]) if mcaps else {}
    rets = {s: scanner.returns(a["c"]) for s, a in active.items()
            if len(a["c"]) > 63 and sum(a["t"][-20:]) / min(20, len(a["t"])) >= c["rs_min_turnover"]}
    rs = scanner.rs_ratings(rets) if len(rets) >= 100 else {}
    out = []
    if len(dates) < c["min_days"]:
        return str(dates[-1]) if dates else None, out
    for sym, a in active.items():
        if a["c"][-1] < c["min_price"] or sum(a["t"][-20:]) / min(20, len(a["t"])) < c["min_turnover"]:
            continue
        if len(a["c"]) >= 200 or a["i"][0] == 0 or (dates[-1] - dates[a["i"][0]]).days > c["ipo_days"]:
            continue
        got = scanner.ipo_metrics(a)
        r = rs.get(sym)
        if got and all(got[1].values()) and r and r["value"] >= c["min_rs"] and cap.get(sym):
            m = got[0]
            out.append({"symbol": sym, "name": ds["names"].get(sym, sym), "cap": cap[sym], "token": ds["tokens"].get(sym),
                        "rs": r, "listed": str(dates[a["i"][0]]), **{k: m[k] for k in (
                            "close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev", "atr")}})
    out.sort(key=lambda x: -x["rs"]["value"])
    return str(dates[-1]), out


def run(add=True, notify=True):
    """Compare with the last run. Returns {"asof", "new": [symbols], "added": [symbols], "errors": [...]}."""
    asof, found = find()
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = None
    seeded = st is not None
    seen = dict((st or {}).get("seen") or {})
    now = {x["symbol"] for x in found}
    new = [x for x in found if x["symbol"] not in seen]
    for x in new:
        seen[x["symbol"]] = asof if seeded else "start"
    for s in list(seen):
        if s not in now:
            del seen[s]
    try:
        STATE_FILE.write_text(json.dumps({"seen": seen, "asof": asof}), encoding="utf-8")
    except OSError:
        pass
    res = {"asof": asof, "new": [x["symbol"] for x in new] if seeded else [], "added": [], "errors": []}
    if not seeded or not add:
        return res
    have = {p["symbol"].upper() for p in picks_store.load()["picks"]}
    for it in new:
        sym = it["symbol"]
        if sym in have:
            continue
        try:
            picks_store.add_pick(sym, it["name"], it["cap"], it["close"], it["hi52"], it["lo52"], it["atr"], it["sma50"],
                                 it["sma200"], sma150=it["sma150"], sma200_prev=it["sma200_prev"], mode="Swing", segment="",
                                 pattern="New listing: IPO criteria passed, RS %s" % it["rs"]["value"],
                                 note="Added automatically on %s (listed %s). Check the live price and news before trading." % (asof, it["listed"]),
                                 ipo=True, asof=asof)
            fields = {"auto": True, "auto_asof": str(asof)}
            if it.get("token"):
                fields.update(scrip_code=int(it["token"]), scrip_verified=False)
            picks_store.set_fields(sym, **fields)
            picks_store.apply_scan(sym, None, it["rs"], asof, source="local bhavcopy percentile vs liquid stocks")
            res["added"].append(sym)
        except Exception as e:
            res["errors"].append("%s: %s" % (sym, str(e)[:100]))
    if notify and res["added"]:
        try:
            import notifier
            notifier.notify("New listing added to the Screener: %s" % ", ".join(res["added"]),
                            "Data to %s. IPO criteria passed; added with levels. Check the live price before trading." % asof)
        except Exception:
            pass
    return res


def watch(interval=1800):
    def newest():
        try:
            return max((p.stat().st_mtime for p in scanner.data_dir().iterdir()), default=0)
        except Exception:
            return 0

    def loop():
        last = None
        while True:
            try:
                m = newest()
                if m != last:
                    run()
                    last = m
            except Exception as e:
                print("[new_listings] %s" % e)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name="new_listings").start()

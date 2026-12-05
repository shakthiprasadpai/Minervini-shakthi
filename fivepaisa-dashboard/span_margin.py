"""SPAN margin estimate for NSE commodity positions, from the exchange's SPAN risk parameter files
(nsccl_o.YYYYMMDD.i01..i09.spn intraday, nsccl_o.YYYYMMDD.s.spn final), kept in `spanfiles/`.

The newest file wins (by its <created> stamp). For one commodity at a time it works out:
  scanning risk   worst loss over the 16 price/volatility scenarios, summed over the file's scan tiers
  calendar spread charge for matched long/short months (priority order from the file)
  short option minimum a floor on short option positions
SPAN margin = the larger of (scanning risk + spread charge) and the short option minimum.
Not included: exposure margin, extreme-loss margin, premium to pay on bought options, delivery margin, or any broker add-on.
"""
import re
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

DIR = Path(__file__).with_name("spanfiles")
MAX_BYTES = 40 * 1024 * 1024
NAME_RE = re.compile(r"^nsccl_o\.(\d{8})\.(i\d{2}|s)\.spn$", re.I)
_CACHE = {}
_LOCK = threading.Lock()


class SpanError(Exception):
    pass


def _t(el, tag, default=None):
    x = el.find(tag)
    return x.text.strip() if x is not None and x.text is not None else default


def _fl(el, tag, default=0.0):
    try:
        return float(_t(el, tag))
    except (TypeError, ValueError):
        return default


def _ra(el):
    r = el.find("ra")
    if r is None:
        return None
    a = [float(x.text) for x in r.findall("a")]
    if len(a) != 16:
        return None
    d = r.find("d")
    return {"a": a, "d": float(d.text) if d is not None and d.text else 0.0}


def _iso(d):
    return "%s-%s-%s" % (d[:4], d[4:6], d[6:8]) if d and len(d) == 8 and d.isdigit() else None


def parse(raw):
    """raw: bytes of a .spn file -> dict. Raises SpanError."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise SpanError("Not a readable SPAN file (invalid XML).")
    if root.tag != "spanFile":
        raise SpanError("Not a SPAN file (no spanFile element).")
    pit = root.find("pointInTime")
    if pit is None:
        raise SpanError("SPAN file has no pointInTime section.")
    out = {"created": _t(root, "created", ""), "date": _iso(_t(pit, "date", "")), "final": _t(pit, "isSetl") == "1", "cc": {}}
    fut_pf, opt_pf = {}, {}
    for ex in pit.iter("exchange"):
        if _t(ex, "exch") != "NSE":
            continue
        for pf in ex.findall("futPf"):
            code = _t(pf, "pfCode")
            lst = fut_pf.setdefault(code, {"cvf": _fl(pf, "cvf", 1.0), "fut": {}})
            for f in pf.findall("fut"):
                pe = _t(f, "pe")
                ra = _ra(f)
                if ra:
                    lst["fut"][pe] = {"price": _fl(f, "p"), "ra": ra, "scan": _fl(f.find("scanRate"), "priceScan") if f.find("scanRate") is not None else 0.0}
        for pf in ex.findall("oopPf"):
            code = _t(pf, "pfCode")
            lst = opt_pf.setdefault(code, {"cvf": _fl(pf, "cvf", 1.0), "series": {}})
            for se in pf.findall("series"):
                pe = _t(se, "pe")
                opts = {}
                for o in se.findall("opt"):
                    ra = _ra(o)
                    if ra:
                        opts[(_t(o, "o"), _fl(o, "k"))] = {"price": _fl(o, "p"), "ra": ra}
                lst["series"][pe] = opts
    for cd in pit.iter("ccDef"):
        cc = _t(cd, "cc")
        tiers = []
        st = cd.find("scanTiers")
        if st is not None:
            for t in st.findall("tier"):
                tiers.append((_t(t, "sPe"), _t(t, "ePe")))
        som = 0.0
        sm = cd.find("somTiers")
        if sm is not None:
            for t in sm.findall("tier"):
                for r in t.findall("rate"):
                    som = max(som, _fl(r, "val"))
        spreads = []
        for ds in cd.findall("dSpread"):
            rate = 0.0
            r = ds.find("rate")
            if r is not None:
                rate = _fl(r, "val")
            legs = [(_t(l, "pe"), _t(l, "rs"), _fl(l, "i", 1.0)) for l in ds.findall("pLeg")]
            if len(legs) == 2 and {legs[0][1], legs[1][1]} == {"A", "B"}:
                spreads.append({"n": int(_t(ds, "spread", "0") or 0), "rate": rate, "legs": legs})
        spreads.sort(key=lambda s: s["n"])
        out["cc"][cc] = {"tiers": tiers, "som": som, "spreads": spreads,
                         "fut": fut_pf.get(cc, {}).get("fut", {}), "series": opt_pf.get(cc, {}).get("series", {}),
                         "cvf": (fut_pf.get(cc) or opt_pf.get(cc) or {}).get("cvf", 1.0),
                         "scan_range": max([f["scan"] for f in fut_pf.get(cc, {}).get("fut", {}).values()] or [0.0])}
    out["cc"] = {k: v for k, v in out["cc"].items() if v["fut"] or v["series"]}
    if not out["cc"]:
        raise SpanError("The SPAN file has no NSE futures or options.")
    return out


def _stamp(p):
    m = NAME_RE.match(p.name)
    return m.group(1) if m else ""


def files():
    return sorted([p for p in DIR.iterdir() if NAME_RE.match(p.name)]) if DIR.is_dir() else []


def _peek(p):
    head = p.read_bytes()[:3000].decode("utf-8", "replace")
    c = re.search(r"<created>(\d+)</created>", head)
    return c.group(1) if c else ""


def newest():
    fs = files()
    if not fs:
        raise FileNotFoundError("No SPAN file yet. Upload nsccl_o...spn files on the SPAN Margin page.")
    return max(fs, key=lambda p: (_peek(p), p.name))


def load():
    p = newest()
    key = (str(p), p.stat().st_mtime)
    with _LOCK:
        if _CACHE.get("key") != key:
            _CACHE["key"], _CACHE["data"] = key, dict(parse(p.read_bytes()), file=p.name)
        return _CACHE["data"]


def save_upload(filename, data):
    name = Path(filename or "").name
    if not NAME_RE.match(name):
        raise SpanError("%s is not a SPAN file name. Expected nsccl_o.YYYYMMDD.i01.spn ... i09.spn or nsccl_o.YYYYMMDD.s.spn." % (name or "(no name)"))
    if len(data) > MAX_BYTES:
        raise SpanError("File is too large (limit 40 MB).")
    meta = parse(data)
    DIR.mkdir(exist_ok=True)
    (DIR / name).write_bytes(data)
    with _LOCK:
        _CACHE.clear()
    return {"name": name, "date": meta["date"], "final": meta["final"], "created": meta["created"]}


def commodities():
    d = load()
    return {"file": d["file"], "date": d["date"], "final": d["final"], "created": d["created"],
            "commodities": sorted(d["cc"])}


def contracts(cc):
    d = load()
    c = d["cc"].get((cc or "").upper())
    if not c:
        raise SpanError("No SPAN data for %s." % cc)
    opts = {}
    for pe, o in c["series"].items():
        opts[_iso(pe)] = {"CE": sorted(k for (t, k) in o if t == "C"), "PE": sorted(k for (t, k) in o if t == "P")}
    return {"commodity": cc.upper(), "file": d["file"], "date": d["date"], "final": d["final"],
            "futures": sorted(_iso(pe) for pe in c["fut"]), "options": dict(sorted(opts.items())),
            "scan_range": c["scan_range"]}


def _tier(tiers, pe):
    if not tiers:
        return 0
    for i, (s, e) in enumerate(tiers):
        if s and e and s <= pe <= e:
            return i
    return len(tiers)      # outside every tier: its own bucket


def calc(cc, positions):
    """positions: [{'kind': 'FUT'|'CE'|'PE', 'expiry': 'YYYY-MM-DD', 'strike': float|None, 'lots': int (+buy / -sell)}]"""
    d = load()
    cc = (cc or "").upper()
    c = d["cc"].get(cc)
    if not c:
        raise SpanError("No SPAN data for %s." % cc)
    if not positions:
        raise SpanError("Add at least one position.")
    if len(positions) > 60:
        raise SpanError("Too many positions (limit 60).")
    legs = []     # (pe, lots, ra, price)
    for i, p in enumerate(positions, 1):
        try:
            lots = int(p["lots"])
        except (KeyError, TypeError, ValueError):
            raise SpanError("Position %d: lots must be a whole number (negative to sell)." % i)
        if lots == 0:
            continue
        if abs(lots) > 100000:
            raise SpanError("Position %d: lots out of range." % i)
        kind = str(p.get("kind", "")).upper()
        pe = str(p.get("expiry", "")).replace("-", "")
        if kind == "FUT":
            f = c["fut"].get(pe)
            if not f:
                raise SpanError("Position %d: no %s future expiring %s." % (i, cc, p.get("expiry")))
            legs.append((pe, lots, f["ra"], f["price"], kind, None))
        elif kind in ("CE", "PE"):
            try:
                k = float(p["strike"])
            except (KeyError, TypeError, ValueError):
                raise SpanError("Position %d: choose a strike." % i)
            o = c["series"].get(pe, {}).get(("C" if kind == "CE" else "P", k))
            if not o:
                raise SpanError("Position %d: no %s %s at %s expiring %s." % (i, cc, kind, p.get("strike"), p.get("expiry")))
            legs.append((pe, lots, o["ra"], o["price"], kind, k))
        else:
            raise SpanError("Position %d: kind must be FUT, CE or PE." % i)
    if not legs:
        raise SpanError("All positions have zero lots.")
    tiers = c["tiers"]
    buckets = {}
    for pe, lots, ra, price, kind, k in legs:
        b = buckets.setdefault(_tier(tiers, pe), [0.0] * 16)
        for j in range(16):
            b[j] += lots * ra["a"][j]
    tier_risk = {}
    for t, arr in buckets.items():
        worst = max(arr)
        tier_risk[t] = {"risk": max(worst, 0.0), "scenario": arr.index(worst) + 1}
    scan = sum(v["risk"] for v in tier_risk.values())
    # calendar spread: net composite delta per expiry, matched in file priority order
    delta = {}
    for pe, lots, ra, price, kind, k in legs:
        delta[pe] = delta.get(pe, 0.0) + lots * ra["d"]
    spread, matched = 0.0, []
    for s in c["spreads"]:
        (pa, _, ia), (pb, _, ib) = sorted(s["legs"], key=lambda l: l[1])   # A then B
        da, db = delta.get(pa, 0.0), delta.get(pb, 0.0)
        if da * db >= 0 or ia <= 0 or ib <= 0:
            continue
        n = min(abs(da) / ia, abs(db) / ib)
        if n < 1e-9:
            continue
        spread += n * s["rate"]
        delta[pa] -= (1 if da > 0 else -1) * n * ia
        delta[pb] -= (1 if db > 0 else -1) * n * ib
        matched.append({"from": _iso(pa), "to": _iso(pb), "units": round(n, 4), "charge": round(n * s["rate"], 2)})
    short_opts = sum(-lots for pe, lots, ra, price, kind, k in legs if kind in ("CE", "PE") and lots < 0)
    som = short_opts * c["som"]
    premium = {"pay": 0.0, "receive": 0.0}
    for pe, lots, ra, price, kind, k in legs:
        if kind in ("CE", "PE"):
            premium["pay" if lots > 0 else "receive"] += abs(lots) * price * c["cvf"]
    total = max(scan + spread, som)
    return {"commodity": cc, "date": d["date"], "file": d["file"], "final": d["final"],
            "scanning_risk": round(scan, 2), "tiers": {str(k): v for k, v in tier_risk.items()},
            "spread_charge": round(spread, 2), "spreads": matched, "short_option_minimum": round(som, 2),
            "span_margin": round(total, 2), "binding": "short option minimum" if som > scan + spread else "scanning risk + spread",
            "premium_to_pay": round(premium["pay"], 2), "premium_to_receive": round(premium["receive"], 2),
            "notes": ["SPAN margin only. Exposure margin, extreme-loss margin and your broker's add-ons are not included.",
                      "Bought options need their premium paid in full; sold options bring premium in. Both are shown separately."]}


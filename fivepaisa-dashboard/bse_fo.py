"""BSE F&O bhavcopy: read the daily BhavCopy_BSE_FO file and answer the dashboard's questions.

Files live in the `bsefo/` folder next to this file (one per trading day, saved as
BhavCopy_BSE_FO_0_0_0_YYYYMMDD_F_0000.csv). Upload one from the BSE F&O page, or copy it in by hand.

Instrument types in the file: STF stock future, IDF index future, STO stock option, IDO index option.
Open interest (OpnIntrst) is in units, not lots: lots = OI / NewBrdLotQty.
"""
import csv
import datetime as dt
import io
import re
import threading
from pathlib import Path

DIR = Path(__file__).with_name("bsefo")
MAX_BYTES = 20 * 1024 * 1024
REQUIRED = ("TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric", "PrvsClsgPric",
            "UndrlygPric", "SttlmPric", "OpnIntrst", "ChngInOpnIntrst", "TtlTradgVol", "NewBrdLotQty")
FUT, OPT = ("STF", "IDF"), ("STO", "IDO")
DATE_RE = re.compile(r"BSE_FO_0_0_0_(\d{8})", re.I)
_CACHE = {}
_LOCK = threading.Lock()


class BseFoError(Exception):
    pass


def _f(x):
    try:
        v = float(str(x).strip())
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse(text):
    """Return {'date': 'YYYY-MM-DD', 'rows': [...]} from the CSV text. Raises BseFoError with a plain message."""
    rd = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    cols = rd.fieldnames or []
    missing = [c for c in REQUIRED if c not in cols]
    if missing:
        raise BseFoError("This is not a BSE F&O bhavcopy (missing columns: %s)." % ", ".join(missing[:4]))
    rows = []
    for r in rd:
        tp = (r.get("FinInstrmTp") or "").strip()
        if tp not in FUT + OPT:
            continue
        close = _f(r["ClsPric"]) or 0.0
        sett = _f(r["SttlmPric"]) or 0.0
        rows.append({
            "tp": tp, "sym": (r["TckrSymb"] or "").strip(), "exp": (r["XpryDt"] or "").strip(),
            "strike": _f(r["StrkPric"]), "ot": (r["OptnTp"] or "").strip(),
            "close": close if close > 0 else sett, "prev": _f(r["PrvsClsgPric"]) or 0.0,
            "spot": _f(r["UndrlygPric"]) or 0.0, "oi": _f(r["OpnIntrst"]) or 0.0,
            "oi_chg": _f(r["ChngInOpnIntrst"]) or 0.0, "vol": _f(r["TtlTradgVol"]) or 0.0,
            "val": _f(r.get("TtlTrfVal")) or 0.0, "lot": int(_f(r["NewBrdLotQty"]) or 0), "date": (r["TradDt"] or "").strip(),
        })
    if not rows:
        raise BseFoError("The file has a header but no futures or options rows. Download the file again once the day's data is published.")
    return {"date": rows[0]["date"], "rows": rows}


def _path(date):
    return DIR / ("BhavCopy_BSE_FO_0_0_0_%s_F_0000.csv" % date.replace("-", ""))


def dates():
    out = []
    if DIR.is_dir():
        for p in DIR.iterdir():
            m = DATE_RE.search(p.name)
            if m and p.suffix.lower() == ".csv":
                d = m.group(1)
                out.append("%s-%s-%s" % (d[:4], d[4:6], d[6:]))
    return sorted(set(out))


def load(date=None):
    ds = dates()
    if not ds:
        raise FileNotFoundError("No BSE F&O file yet. Upload BhavCopy_BSE_FO_... on the BSE F&O page.")
    date = date or ds[-1]
    if date not in ds:
        raise FileNotFoundError("No BSE F&O file for %s." % date)
    p = next(q for q in DIR.iterdir() if DATE_RE.search(q.name) and q.suffix.lower() == ".csv"
             and "%s-%s-%s" % (DATE_RE.search(q.name).group(1)[:4], DATE_RE.search(q.name).group(1)[4:6],
                               DATE_RE.search(q.name).group(1)[6:]) == date)
    key = (str(p), p.stat().st_mtime)
    with _LOCK:
        if _CACHE.get("key") != key:
            _CACHE["key"], _CACHE["data"] = key, parse(p.read_text(encoding="utf-8-sig", errors="replace"))
        return _CACHE["data"]


def save_upload(filename, data):
    """Validate an uploaded file and store it. Returns {'date', 'rows'}."""
    if len(data) > MAX_BYTES:
        raise BseFoError("File is too large (limit 20 MB).")
    name = (filename or "").strip()
    if "_CO_" in name.upper():
        raise BseFoError("%s is a BSE_CO file. Only BSE_FO files are used here." % name)
    parsed = parse(data.decode("utf-8-sig", errors="replace"))
    m = DATE_RE.search(name)
    if m and not parsed["date"].replace("-", "") == m.group(1):
        raise BseFoError("The file name says %s but the data is for %s." % (m.group(1), parsed["date"]))
    DIR.mkdir(exist_ok=True)
    _path(parsed["date"]).write_bytes(data)
    with _LOCK:
        _CACHE.clear()
    return {"date": parsed["date"], "rows": len(parsed["rows"])}


def _pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else None


def _near(exps, today):
    ok = [e for e in sorted(set(exps)) if e >= today]
    return ok[0] if ok else (sorted(set(exps))[0] if exps else None)


def summary(date=None):
    data = load(date)
    today = data["date"]
    rows = data["rows"]
    futures, symbols = [], {}
    for r in rows:
        if r["tp"] in FUT:
            lot = r["lot"] or 1
            futures.append({"symbol": r["sym"], "kind": "index" if r["tp"] == "IDF" else "stock", "expiry": r["exp"],
                            "close": r["close"], "prev": r["prev"], "chg_pct": _pct(r["close"], r["prev"]),
                            "spot": r["spot"], "basis_pct": _pct(r["close"], r["spot"]), "oi": r["oi"],
                            "oi_lots": round(r["oi"] / lot, 1), "oi_chg": r["oi_chg"], "volume": r["vol"], "lot": r["lot"]})
    futures.sort(key=lambda x: (x["kind"], x["symbol"], x["expiry"]))
    by_sym = {}
    for f in futures:
        by_sym.setdefault(f["symbol"], []).append(f)
    opt_oi = {}
    for r in rows:
        if r["tp"] == "STO" and r["oi"] > 0:
            d = opt_oi.setdefault(r["sym"], {}).setdefault(r["exp"], {"CE": {}, "PE": {}})
            d[r["ot"]][r["strike"]] = d[r["ot"]].get(r["strike"], 0) + r["oi"]
    for sym in {r["sym"] for r in rows if r["tp"] in ("STF", "STO")}:
        s = {"fut": None, "pcr": None, "call_wall": None, "put_wall": None, "opt_expiry": None}
        fs = by_sym.get(sym)
        if fs:
            n = _near([x["expiry"] for x in fs], today)
            f = next(x for x in fs if x["expiry"] == n)
            s["fut"] = {"expiry": n, "close": f["close"], "basis_pct": f["basis_pct"], "chg_pct": f["chg_pct"],
                        "oi": f["oi"], "oi_lots": f["oi_lots"], "oi_chg": f["oi_chg"], "lot": f["lot"]}
        if sym in opt_oi:
            n = _near(list(opt_oi[sym]), today)
            ce, pe = opt_oi[sym][n]["CE"], opt_oi[sym][n]["PE"]
            tc, tp = sum(ce.values()), sum(pe.values())
            s["pcr"] = round(tp / tc, 2) if tc else None
            s["call_wall"] = max(ce, key=ce.get) if ce else None
            s["put_wall"] = max(pe, key=pe.get) if pe else None
            s["opt_expiry"] = n
        symbols[sym] = s
    idx = {}
    for r in rows:
        if r["tp"] == "IDO":
            idx.setdefault(r["sym"], set()).add(r["exp"])
    counts = {}
    for r in rows:
        counts[r["tp"]] = counts.get(r["tp"], 0) + 1
    return {"date": today, "files": dates(), "counts": counts, "futures": futures, "symbols": symbols,
            "index_expiries": {k: sorted(v) for k, v in idx.items()},
            "note": "OI is in units; lots = OI / lot size. Stock options and futures on BSE are thinly traded."}


def chain(symbol, expiry=None, date=None):
    data = load(date)
    today = data["date"]
    symbol = (symbol or "").upper()
    rows = [r for r in data["rows"] if r["tp"] in OPT and r["sym"] == symbol]
    if not rows:
        raise BseFoError("No options for %s in the %s file." % (symbol, today))
    live = [r["exp"] for r in rows if r["oi"] > 0]
    expiries = sorted({r["exp"] for r in rows if r["exp"] >= today})
    expiry = expiry or _near(live or [r["exp"] for r in rows], today)
    if expiry not in {r["exp"] for r in rows}:
        raise BseFoError("No %s options expire on %s." % (symbol, expiry))
    strikes = {}
    spot = 0.0
    for r in rows:
        if r["exp"] != expiry or r["strike"] is None:
            continue
        spot = r["spot"] or spot
        k = strikes.setdefault(r["strike"], {"strike": r["strike"], "CE": None, "PE": None})
        k[r["ot"]] = {"close": r["close"], "prev": r["prev"], "oi": r["oi"], "oi_chg": r["oi_chg"], "vol": r["vol"]}
    out = [strikes[s] for s in sorted(strikes) if any(strikes[s][o] and (strikes[s][o]["oi"] or strikes[s][o]["vol"]) for o in ("CE", "PE"))]
    lot = next((r["lot"] for r in rows if r["exp"] == expiry), 0)
    tc = sum((s["CE"] or {}).get("oi", 0) for s in out)
    tp = sum((s["PE"] or {}).get("oi", 0) for s in out)
    atm = min((s["strike"] for s in out), key=lambda k: abs(k - spot), default=None)
    pain, best = None, None
    for s in out:
        k = s["strike"]
        tot = sum((o["CE"] or {}).get("oi", 0) * max(0.0, k - o["strike"]) + (o["PE"] or {}).get("oi", 0) * max(0.0, o["strike"] - k) for o in out)
        if best is None or tot < best:
            best, pain = tot, k
    return {"date": today, "symbol": symbol, "expiry": expiry, "expiries": expiries, "spot": spot, "atm": atm, "lot": lot,
            "pcr": round(tp / tc, 2) if tc else None, "call_oi": tc, "put_oi": tp, "max_pain": pain, "strikes": out}

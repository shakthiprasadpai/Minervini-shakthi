"""NSE and BSE commodity derivatives bhavcopy (BSE files, BhavCopy_BSE_CO_..., are read from `bseco/` and merged in with an `ex` tag)
NSE commodity derivatives bhavcopy (BhavCopy_NSE_CO_0_0_0_YYYYMMDD_F_0000.csv), kept in `nseco/`.

COF = commodity future, FUO / COO = option (on a future / on the commodity itself).
Quantities are in the contract's own units (OI is number of contracts here).
The smaller NSE files (CO_NSE_FO/OP, fut/of/oo/opt summaries) are subsets of this file, so only this one is used.
"""
import csv
import io
import re
import threading
from pathlib import Path

DIR = Path(__file__).with_name("nseco")
BDIR = Path(__file__).with_name("bseco")
MAX_BYTES = 40 * 1024 * 1024
REQUIRED = ("TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric", "PrvsClsgPric",
            "UndrlygPric", "SttlmPric", "OpnIntrst", "ChngInOpnIntrst", "TtlTradgVol", "TtlTrfVal", "NewBrdLotQty")
FUT, OPT = ("COF",), ("FUO", "COO")
DATE_RE = re.compile(r"NSE_CO_0_0_0_(\d{8})", re.I)
BDATE_RE = re.compile(r"BSE_CO_0_0_0_(\d{8})", re.I)


def _is_fut(tp):
    return tp.endswith("F")


def _is_opt(tp):
    return tp.endswith("O")
_CACHE = {}
_LOCK = threading.Lock()


class NseCoError(Exception):
    pass


def _f(x):
    try:
        v = float(str(x).strip())
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse(text, ex="NSE"):
    rd = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    missing = [c for c in REQUIRED if c not in (rd.fieldnames or [])]
    if missing:
        raise NseCoError("This is not an NSE commodity bhavcopy (missing columns: %s)." % ", ".join(missing[:4]))
    rows = []
    for r in rd:
        tp = (r["FinInstrmTp"] or "").strip()
        if not (_is_fut(tp) or _is_opt(tp)) or (ex == "NSE" and tp not in FUT + OPT):
            continue
        sett = _f(r["SttlmPric"]) or 0.0
        close = _f(r["ClsPric"]) or 0.0
        rows.append({"ex": ex, "tp": tp, "sym": r["TckrSymb"].strip(), "exp": r["XpryDt"].strip(), "strike": _f(r["StrkPric"]),
                     "ot": (r["OptnTp"] or "").strip(), "close": close, "traded": close > 0, "sett": sett,
                     "prev": _f(r["PrvsClsgPric"]) or 0.0, "spot": _f(r["UndrlygPric"]) or 0.0, "oi": _f(r["OpnIntrst"]) or 0.0,
                     "oi_chg": _f(r["ChngInOpnIntrst"]) or 0.0, "vol": _f(r["TtlTradgVol"]) or 0.0, "val": _f(r["TtlTrfVal"]) or 0.0,
                     "lot": int(_f(r["NewBrdLotQty"]) or 0), "date": r["TradDt"].strip()})
    if not rows:
        raise NseCoError("The file has a header but no commodity futures or options rows.")
    return {"date": rows[0]["date"], "rows": rows}


def _files(d, rx):
    out = {}
    if d.is_dir():
        for p in d.iterdir():
            m = rx.search(p.name)
            if m and p.suffix.lower() == ".csv":
                out[m.group(1)] = p
    return out


def dates():
    out = set()
    for d, rx in ((DIR, DATE_RE), (BDIR, BDATE_RE)):
        for k in _files(d, rx):
            out.add("%s-%s-%s" % (k[:4], k[4:6], k[6:]))
    return sorted(out)


def load(date=None):
    ds = dates()
    if not ds:
        raise FileNotFoundError("No commodity file yet. Upload BhavCopy_NSE_CO_... or BhavCopy_BSE_CO_... on the NSE Commodity page.")
    date = date or ds[-1]
    if date not in ds:
        raise FileNotFoundError("No commodity file for %s." % date)
    k = date.replace("-", "")
    picks = [(ex, _files(d, rx).get(k)) for ex, d, rx in (("NSE", DIR, DATE_RE), ("BSE", BDIR, BDATE_RE))]
    picks = [(ex, p) for ex, p in picks if p]
    key = tuple((str(p), p.stat().st_mtime) for _, p in picks)
    with _LOCK:
        if _CACHE.get("key") != key:
            rows, errs = [], []
            for ex, p in picks:
                try:
                    rows += parse(p.read_text(encoding="utf-8-sig", errors="replace"), ex)["rows"]
                except NseCoError as e:
                    if ex == "NSE" or len(picks) == 1:
                        raise
                    errs.append("BSE: %s" % e)
            _CACHE["key"], _CACHE["data"] = key, {"date": rows[0]["date"] if rows else date, "rows": rows, "errors": errs,
                                                  "exchanges": sorted({ex for ex, _ in picks})}
        return _CACHE["data"]


def save_upload(filename, data):
    if len(data) > MAX_BYTES:
        raise NseCoError("File is too large (limit 40 MB).")
    name = (filename or "").strip()
    bse = "BSE_CO" in name.upper()
    if "BSE_" in name.upper() and not bse:
        raise NseCoError("%s is a BSE file. Use the BSE F&O page for it." % name)
    parsed = parse(data.decode("utf-8-sig", errors="replace"), "BSE" if bse else "NSE")
    m = (BDATE_RE if bse else DATE_RE).search(name)
    if m and parsed["date"].replace("-", "") != m.group(1):
        raise NseCoError("The file name says %s but the data is for %s." % (m.group(1), parsed["date"]))
    d = BDIR if bse else DIR
    d.mkdir(exist_ok=True)
    (d / ("BhavCopy_%s_CO_0_0_0_%s_F_0000.csv" % ("BSE" if bse else "NSE", parsed["date"].replace("-", "")))).write_bytes(data)
    with _LOCK:
        _CACHE.clear()
    return {"date": parsed["date"], "rows": len(parsed["rows"]), "exchange": "BSE" if bse else "NSE"}


def _pct(a, b):
    return round((a / b - 1) * 100, 2) if a and b else None


def _near(exps, today):
    ok = sorted({e for e in exps if e >= today})
    return ok[0] if ok else (sorted(set(exps))[0] if exps else None)


def summary(date=None):
    data = load(date)
    today, rows = data["date"], data["rows"]
    futures = []
    for r in rows:
        if _is_fut(r["tp"]):
            px = r["close"] if r["traded"] else r["sett"]
            futures.append({"ex": r["ex"], "symbol": r["sym"], "expiry": r["exp"], "price": px, "traded": r["traded"], "settle": r["sett"],
                            "oi": r["oi"], "oi_chg": r["oi_chg"],
                            "volume": r["vol"], "value": r["val"], "lot": r["lot"]})
    futures.sort(key=lambda x: (-x["value"], x["symbol"], x["expiry"]))
    opts = {}
    for r in rows:
        if _is_opt(r["tp"]):
            o = opts.setdefault((r["ex"], r["sym"]), {"ex": r["ex"], "symbol": r["sym"], "oi_ce": 0.0, "oi_pe": 0.0, "volume": 0.0, "value": 0.0, "expiries": {}})
            o["oi_ce" if r["ot"] == "CE" else "oi_pe"] += r["oi"]
            o["volume"] += r["vol"]
            o["value"] += r["val"]
            e = o["expiries"].setdefault(r["exp"], 0.0)
            o["expiries"][r["exp"]] = e + r["oi"]
    options = []
    for o in opts.values():
        o["pcr"] = round(o["oi_pe"] / o["oi_ce"], 2) if o["oi_ce"] else None
        o["expiries"] = sorted(e for e, oi in o["expiries"].items() if oi > 0 or e >= today)
        options.append(o)
    options.sort(key=lambda o: -o["value"])
    fval = sum(f["value"] for f in futures)
    oval = sum(o["value"] for o in options)
    return {"date": today, "files": dates(), "exchanges": data.get("exchanges", ["NSE"]), "errors": data.get("errors", []), "futures": futures, "options": options,
            "turnover": {"futures": fval, "options": oval, "traded_futures": sum(1 for f in futures if f["traded"]),
                         "contracts_listed": len(futures)},
            "note": "Value is traded turnover in rupees. Unmoved contracts show the exchange settlement price."}


def chain(symbol, expiry=None, date=None, ex=None):
    data = load(date)
    today = data["date"]
    symbol = (symbol or "").upper()
    rows = [r for r in data["rows"] if _is_opt(r["tp"]) and r["sym"] == symbol]
    have = {r["ex"] for r in rows}
    ex = (ex or ("NSE" if "NSE" in have else "BSE")).upper()
    rows = [r for r in rows if r["ex"] == ex]
    if not rows:
        raise NseCoError("No options for %s in the %s file." % (symbol, today))
    live = [r["exp"] for r in rows if r["oi"] > 0]
    expiries = sorted({r["exp"] for r in rows if r["exp"] >= today})
    expiry = expiry or _near(live or [r["exp"] for r in rows], today)
    if expiry not in {r["exp"] for r in rows}:
        raise NseCoError("No %s options expire on %s." % (symbol, expiry))
    strikes, spot = {}, 0.0
    for r in rows:
        if r["exp"] != expiry or r["strike"] is None:
            continue
        spot = r["spot"] or spot
        k = strikes.setdefault(r["strike"], {"strike": r["strike"], "CE": None, "PE": None})
        k[r["ot"]] = {"close": r["close"] if r["traded"] else r["sett"], "traded": r["traded"], "oi": r["oi"], "oi_chg": r["oi_chg"], "vol": r["vol"]}
    out = [strikes[s] for s in sorted(strikes) if any(strikes[s][o] and (strikes[s][o]["oi"] or strikes[s][o]["vol"]) for o in ("CE", "PE"))]
    tc = sum((s["CE"] or {}).get("oi", 0) for s in out)
    tp = sum((s["PE"] or {}).get("oi", 0) for s in out)
    atm = min((s["strike"] for s in out), key=lambda k: abs(k - spot), default=None)
    pain, best = None, None
    for s in out:
        k = s["strike"]
        tot = sum((o["CE"] or {}).get("oi", 0) * max(0.0, k - o["strike"]) + (o["PE"] or {}).get("oi", 0) * max(0.0, o["strike"] - k) for o in out)
        if best is None or tot < best:
            best, pain = tot, k
    return {"date": today, "ex": ex, "symbol": symbol, "expiry": expiry, "expiries": expiries, "spot": spot, "atm": atm,
            "pcr": round(tp / tc, 2) if tc else None, "call_oi": tc, "put_oi": tp, "max_pain": pain, "strikes": out}

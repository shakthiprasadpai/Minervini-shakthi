"""Exchange margin/collateral files: share haircuts, mutual-fund haircuts, and MCX commodity data.

Files live in `marginfiles/` (names keep the exchange's own pattern, one per day):
  APPSEC_ALL_DDMMYYYY.CSV      every security with valuation price and haircut % (header row)
  APPSEC_COLLVAL_DDMMYYYY.csv  the shares accepted as collateral (no header: no, symbol, ISIN, price, haircut %)
  MF_VAR_DDMMYYYY.csv          mutual fund haircuts (ISIN, scheme code, series, type, haircut %, NAV)
  CO_sett_prce_DDMMYYYY.csv    commodity futures settlement prices
  CO_VOLT_DDMMYYYY.csv         commodity volatility
  CO_oi_cli_limit_DD-MON-YYYY.lst / CO_oi_tm_limit_DD-MON-YYYY.lst   open interest limits (client / trading member)
Haircut is the % cut taken off a security's value when it is pledged as margin.
"""
import csv
import datetime as dt
import re
import threading
from pathlib import Path

DIR = Path(__file__).with_name("marginfiles")
MAX_BYTES = 20 * 1024 * 1024
KINDS = {
    "all": re.compile(r"^APPSEC_ALL_(\d{8})\.csv$", re.I),
    "coll": re.compile(r"^APPSEC_COLLVAL_(\d{8})\.csv$", re.I),
    "mf": re.compile(r"^MF_VAR_(\d{8})\.csv$", re.I),
    "sett": re.compile(r"^CO_sett_prce_(\d{8})\.csv$", re.I),
    "volt": re.compile(r"^CO_VOLT_(\d{8})\.csv$", re.I),
    "cli": re.compile(r"^CO_oi_cli_limit_(\d{2}-[A-Z]{3}-\d{4})\.lst$", re.I),
    "tm": re.compile(r"^CO_oi_tm_limit_(\d{2}-[A-Z]{3}-\d{4})\.lst$", re.I),
}
_CACHE = {}
_LOCK = threading.Lock()


class MarginError(Exception):
    pass


def _f(x):
    try:
        v = float(str(x).strip())
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def _iso(kind, token):
    fmt = "%d%m%Y" if len(token) == 8 else "%d-%b-%Y"
    return dt.datetime.strptime(token.title() if "-" in token else token, fmt).date().isoformat()


def classify(name):
    """Return (kind, iso_date) for a file name, or None."""
    name = Path(name or "").name
    for kind, rx in KINDS.items():
        m = rx.match(name)
        if m:
            try:
                return kind, _iso(kind, m.group(1))
            except ValueError:
                return None
    return None


def files():
    """{kind: {date: Path}}"""
    out = {k: {} for k in KINDS}
    if DIR.is_dir():
        for p in DIR.iterdir():
            c = classify(p.name)
            if c:
                out[c[0]][c[1]] = p
    return out


def _read(p):
    return p.read_text(encoding="utf-8-sig", errors="replace")


def _parse_all(text):
    rd = csv.reader(text.splitlines())
    head = next(rd, [])
    if [h.strip().lower() for h in head[:5]] != ["sr. no.", "symbol", "isin", "valuation price", "applicable haircut"]:
        raise MarginError("Not an APPSEC_ALL file (unexpected header).")
    out = {}
    for r in rd:
        if len(r) >= 5 and _f(r[4]) is not None:
            out[r[1].strip()] = {"sym": r[1].strip(), "isin": r[2].strip(), "price": _f(r[3]), "haircut": _f(r[4])}
    if not out:
        raise MarginError("The APPSEC_ALL file has no rows.")
    return out


def _parse_coll(text):
    out = {}
    for r in csv.reader(text.splitlines()):
        if len(r) >= 5 and _f(r[4]) is not None and _f(r[3]) is not None:
            out[r[1].strip()] = {"sym": r[1].strip(), "isin": r[2].strip(), "price": _f(r[3]), "haircut": _f(r[4])}
    if not out:
        raise MarginError("The APPSEC_COLLVAL file has no rows.")
    return out


def _parse_mf(text):
    rd = csv.DictReader(text.splitlines())
    if not rd.fieldnames or [h.strip().upper() for h in rd.fieldnames[:6]] != ["ISIN", "SYMBOL", "SERIES", "TYPE", "HAIRCUT", "NAV"]:
        raise MarginError("Not an MF_VAR file (unexpected header).")
    out = []
    for r in rd:
        out.append({"isin": r["ISIN"].strip(), "code": r["SYMBOL"].strip(), "series": r["SERIES"].strip(), "type": r["TYPE"].strip(),
                    "haircut": _f(r["HAIRCUT"]), "nav": _f(r["NAV"])})
    if not out:
        raise MarginError("The MF_VAR file has no rows.")
    return out


def _parse_sett(text, today=None):
    rd = csv.DictReader(text.splitlines())
    if not rd.fieldnames or [h.strip().upper() for h in rd.fieldnames[:5]] != ["DATE", "INSTRUMENT", "UNDERLYING", "EXPIRY DATE", "MTM SETTLEMENT PRICE"]:
        raise MarginError("Not a CO_sett_prce file (unexpected header).")
    rows = []
    for r in rd:
        ins = r["INSTRUMENT"].strip()
        if not ins.startswith("FUT") or not r["EXPIRY DATE"].strip():
            continue
        try:
            exp = dt.datetime.strptime(r["EXPIRY DATE"].strip().title(), "%d-%b-%Y").date().isoformat()
        except ValueError:
            continue
        rows.append({"under": r["UNDERLYING"].strip(), "group": ins, "expiry": exp, "price": _f(r["MTM SETTLEMENT PRICE"])})
    if not rows:
        raise MarginError("The commodity settlement file has no futures rows.")
    return rows


def _parse_volt(text):
    rd = csv.reader(text.splitlines())
    head = [h.strip().upper() for h in next(rd, [])]
    if not head or head[0] != "DATE" or "SYMBOL" not in head:
        raise MarginError("Not a CO_VOLT file (unexpected header).")
    i = head.index("APPLICABLE ANNUALISED VOLATILITY") if "APPLICABLE ANNUALISED VOLATILITY" in head else len(head) - 1
    return {r[1].strip(): _f(r[i]) for r in rd if len(r) > i and r[1].strip()}


def _parse_limit(text):
    rd = csv.reader(text.splitlines())
    next(rd, None)
    return {r[0].strip(): {"fut": _f(r[1]), "opt": _f(r[2]), "unit": r[3].strip()} for r in rd if len(r) >= 4 and r[0].strip()}


PARSERS = {"all": _parse_all, "coll": _parse_coll, "mf": _parse_mf, "sett": _parse_sett, "volt": _parse_volt, "cli": _parse_limit, "tm": _parse_limit}


def load(kind, date=None):
    fs = files()[kind]
    if not fs:
        return None, None
    date = date or max(fs)
    p = fs.get(date)
    if p is None:
        return None, None
    key = (kind, str(p), p.stat().st_mtime)
    with _LOCK:
        if key not in _CACHE:
            _CACHE.clear() if len(_CACHE) > 12 else None
            _CACHE[key] = PARSERS[kind](_read(p))
        return _CACHE[key], date


def save_upload(filename, data):
    c = classify(filename)
    if not c:
        raise MarginError("%s is not a margin or commodity file I know. Expected names like APPSEC_ALL_26112026.CSV, APPSEC_COLLVAL_..., MF_VAR_..., CO_sett_prce_..., CO_VOLT_..., CO_oi_cli_limit_... or CO_oi_tm_limit_..." % (Path(filename or "").name or "(no name)"))
    if len(data) > MAX_BYTES:
        raise MarginError("File is too large (limit 20 MB).")
    kind, date = c
    PARSERS[kind](data.decode("utf-8-sig", errors="replace"))   # validates, raises MarginError
    DIR.mkdir(exist_ok=True)
    name = Path(filename).name
    for old in [p for d, p in files()[kind].items() if d == date]:
        old.unlink() if old.name != name else None
    (DIR / name).write_bytes(data)
    with _LOCK:
        _CACHE.clear()
    return {"kind": kind, "date": date, "name": name}


def haircuts(symbols, date=None):
    """Haircut and collateral status for NSE symbols. Uses the newest APPSEC_ALL, and COLLVAL for the same or latest date."""
    al, d1 = load("all", date)
    co, d2 = load("coll", date or d1)
    out = {}
    for s in symbols:
        s = s.upper()
        a = (al or {}).get(s)
        c = (co or {}).get(s)
        if a or c:
            x = c or a
            out[s] = {"haircut": x["haircut"], "price": x["price"], "collateral": bool(c)}
    return {"date": d1 or d2, "coll_date": d2, "symbols": out}


def lookup(q, kind="all", date=None, limit=60):
    q = (q or "").strip().upper()
    if len(q) < 2:
        raise MarginError("Type at least 2 characters.")
    if kind == "mf":
        rows, d = load("mf", date)
        if rows is None:
            raise FileNotFoundError("No MF_VAR file yet.")
        hits = [r for r in rows if q in r["isin"].upper() or q in r["code"].upper()]
        return {"date": d, "kind": "mf", "total": len(hits), "rows": hits[:limit],
                "note": "MF_VAR lists scheme codes and ISINs, not scheme names."}
    al, d = load("all", date)
    if al is None:
        raise FileNotFoundError("No APPSEC_ALL file yet.")
    co, d2 = load("coll", d)
    hits = [dict(r, collateral=bool(co and r["sym"] in co)) for r in al.values() if q in r["sym"].upper() or q in r["isin"].upper()]
    hits.sort(key=lambda r: (r["sym"].upper() != q, not r["collateral"], r["sym"]))
    return {"date": d, "kind": "all", "total": len(hits), "rows": hits[:limit], "coll_date": d2}


def commodities(date=None):
    sett, d = load("sett", date)
    if sett is None:
        raise FileNotFoundError("No commodity settlement file yet.")
    vol, _ = load("volt", d)
    cli, _ = load("cli", dt.datetime.strptime(d, "%Y-%m-%d").strftime("%Y-%m-%d"))
    tm, _ = load("tm", d)
    by = {}
    for r in sett:
        by.setdefault(r["under"], []).append(r)
    out = []
    for u, rs in sorted(by.items()):
        rs.sort(key=lambda r: r["expiry"])
        near = next((r for r in rs if r["expiry"] >= d), rs[0])
        nxt = next((r for r in rs if r["expiry"] > near["expiry"]), None)
        item = {"symbol": u, "group": near["group"][3:], "near_expiry": near["expiry"], "near": near["price"],
                "next_expiry": nxt["expiry"] if nxt else None, "next": nxt["price"] if nxt else None,
                "carry_pct": round((nxt["price"] / near["price"] - 1) * 100, 2) if nxt and near["price"] and nxt["price"] else None,
                "contracts": len(rs), "vol": (vol or {}).get(u)}
        for tag, lim in (("client", cli), ("member", tm)):
            l = (lim or {}).get(u)
            item[tag + "_fut"] = l["fut"] if l else None
            item["unit"] = item.get("unit") or (l["unit"] if l else None)
        out.append(item)
    return {"date": d, "rows": out}


def summary():
    fs = files()
    return {"files": {k: sorted(v) for k, v in fs.items()},
            "date": max(fs["all"]) if fs["all"] else None,
            "counts": {k: len(load(k)[0] or []) for k in ("all", "coll", "mf") if fs[k]}}

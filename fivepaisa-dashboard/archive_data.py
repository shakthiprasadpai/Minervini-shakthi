"""Archive of old exchange files (BSE equity EQ file, legacy BSE F&O bhavcopy, BSE commodity market statistics).

Files live in `archive/`. Nothing here is read by the Minervini scanner. Kinds are detected from the header row.
Legacy BSE F&O caveat: for option rows the 'Close' column holds the underlying level, not the option price, so the
option close is approximated by the day's open and flagged as approximate.
"""
import csv
import datetime as dt
import io
import re
import threading
from pathlib import Path

DIR = Path(__file__).with_name("archive")
MAX_BYTES = 20 * 1024 * 1024
LOTS = {"SENSEX": 10, "BANKEX": 15}
_LOCK = threading.Lock()
_CACHE = {}


class ArchiveError(Exception):
    pass


def _f(x):
    try:
        return float(str(x).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def detect(text):
    head = text.lstrip("﻿").split("\n", 1)[0]
    if head.startswith("SC_CODE,"):
        return "bse_eq"
    if head.startswith("Contract Type,Symbol,Expiry"):
        return "bse_fo_legacy"
    if head.startswith("Market Statistics Date"):
        return "bcx"
    raise ArchiveError("Unknown file. Expected the BSE equity EQ file, the legacy BSE F&O bhavcopy or a BCX market statistics file.")


def _d(s, fmts):
    for f in fmts:
        try:
            return dt.datetime.strptime(s.strip(), f).date().isoformat()
        except ValueError:
            pass
    return ""


def parse(text):
    text = text.lstrip("﻿")
    kind = detect(text)
    rd = csv.DictReader(io.StringIO(text))
    rows = []
    if kind == "bse_eq":
        for r in rd:
            c = _f(r["CLOSE"]); p = _f(r["PREVCLOSE"])
            if c is None:
                continue
            rows.append({"code": r["SC_CODE"].strip(), "name": r["SC_NAME"].strip(), "grp": r["SC_GROUP"].strip(),
                         "open": _f(r["OPEN"]), "high": _f(r["HIGH"]), "low": _f(r["LOW"]), "close": c, "prev": p,
                         "chg": round((c - p) / p * 100, 2) if p else 0.0, "trades": _f(r["NO_TRADES"]) or 0,
                         "qty": _f(r["NO_OF_SHRS"]) or 0, "turnover": _f(r["NET_TURNOV"]) or 0})
        return {"kind": kind, "date": "", "rows": rows}
    if kind == "bse_fo_legacy":
        date = ""
        for r in rd:
            t = r["Contract Type"].strip()
            if t not in ("IO", "IF"):
                continue
            sym = r["Symbol"].strip()
            und = re.match(r"[A-Z&\-]+", sym).group(0)
            if t == "IF" and und.endswith("FUT"):
                und = und[:-3]
            date = date or _d(r["L T Date"], ["%d %b %Y"])
            o, h, l, c = (_f(r[k]) for k in ("Open", "High", "Low", "Close"))
            rows.append({"tp": t, "sym": sym, "und": und, "exp": _d(r["Expiry"], ["%d %b %Y"]), "strike": _f(r["Strike"]),
                         "ot": {"CALL": "CE", "PUT": "PE"}.get(r["Option Type"].strip().upper(), ""),
                         "open": o, "high": h, "low": l, "close": c, "contracts": _f(r["Contracts Traded"]) or 0,
                         "oi": _f(r["Open Interest"]) or 0, "oi_chg": _f(r["Change in OI"]) or 0})
        return {"kind": kind, "date": date, "rows": rows}
    for r in rd:
        rows.append({"date": _d(r["Market Statistics Date"], ["%d-%b-%Y"]), "type": r["Instrument Name / Product Type"].strip(),
                     "sym": r["Asset symbol"].strip(), "exp": _d(r["Expiry Date"], ["%d-%b-%Y"]), "strike": _f(r["Strike Price"]),
                     "ot": r["Options Type"].strip(), "prev": _f(r["Previous Close Price"]), "open": _f(r["Open Price"]),
                     "high": _f(r["High Price"]), "low": _f(r["Low Price"]), "close": _f(r["Closing Price"]),
                     "qty": _f(r["Total Quantity Traded"]), "value_k": _f(r["Total Value traded (in thousands)"]),
                     "underlying": _f(r["Underlying Price"]), "unit": r["Price Quotation Unit"].strip(),
                     "oi": _f(r["Open Interest"]), "trades": _f(r["Number of Trades"]), "ccy": r["Trading Currency"].strip()})
    return {"kind": kind, "date": rows[0]["date"] if rows else "", "rows": rows}


def legacy_to_udiff(parsed):
    """Convert legacy BSE F&O rows to the UDiFF text bse_fo.parse reads. Option closes are approximated by the open."""
    spot = {}
    for r in parsed["rows"]:
        if r["tp"] == "IO" and r["close"]:
            spot[r["und"]] = r["close"]
    cols = ["TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric", "PrvsClsgPric", "UndrlygPric",
            "SttlmPric", "OpnIntrst", "ChngInOpnIntrst", "TtlTradgVol", "NewBrdLotQty", "TtlTrfVal"]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(cols)
    for r in parsed["rows"]:
        opt = r["tp"] == "IO"
        close = r["open"] if opt else r["close"]
        w.writerow([parsed["date"], "IDO" if opt else "IDF", r["und"], r["exp"], r["strike"] if opt else "", r["ot"] if opt else "",
                    close or 0, 0, spot.get(r["und"], r["close"] if not opt else 0), close or 0, r["oi"], r["oi_chg"], r["contracts"],
                    LOTS.get(r["und"], 1), 0])
    return out.getvalue()


def _name(kind, date):
    return {"bse_eq": "EQ%s.CSV", "bse_fo_legacy": "bhavcopy%s.csv", "bcx": "BCX_MS_%s.CSV"}[kind] % date.replace("-", "")


def save_upload(filename, data):
    if len(data) > MAX_BYTES:
        raise ArchiveError("File is too large (limit 20 MB).")
    text = data.decode("utf-8-sig", errors="replace")
    p = parse(text)
    date = p["date"]
    if p["kind"] == "bse_eq":
        m = re.search(r"EQ(\d{2})(\d{2})(\d{2})", filename or "", re.I)
        date = "20%s-%s-%s" % (m.group(3), m.group(2), m.group(1)) if m else ""
        if not date:
            raise ArchiveError("Name the equity file EQDDMMYY.CSV so the day can be read from it.")
    if not date:
        raise ArchiveError("Could not read a trading date from the file.")
    DIR.mkdir(exist_ok=True)
    (DIR / _name(p["kind"], date)).write_bytes(data)
    with _LOCK:
        _CACHE.clear()
    out = {"kind": p["kind"], "date": date, "rows": len(p["rows"])}
    if p["kind"] == "bse_fo_legacy":
        import bse_fo
        bse_fo.DIR.mkdir(exist_ok=True)
        bse_fo._path(date).write_text(legacy_to_udiff(p), encoding="utf-8")
        with bse_fo._LOCK:
            bse_fo._CACHE.clear()
        out["loaded_into_bsefo"] = True
    return out


def _dated(path, kind):
    m = {"bse_eq": r"EQ(\d{2})(\d{2})(\d{2})", "bse_fo_legacy": None, "bcx": r"(\d{4})(\d{2})(\d{2})"}[kind]
    n = path.name
    if kind == "bse_eq":
        mm = re.search(m, n, re.I)
        return "20%s-%s-%s" % (mm.group(3), mm.group(2), mm.group(1)) if mm else ""
    if kind == "bcx":
        mm = re.search(m, n)
        return "%s-%s-%s" % mm.groups() if mm else ""
    mm = re.search(r"(\d{2})-(\d{2})-(\d{2})", n)
    return "20%s-%s-%s" % (mm.group(3), mm.group(2), mm.group(1)) if mm else ""


def files():
    out = []
    if DIR.is_dir():
        for p in sorted(DIR.iterdir()):
            if p.suffix.lower() != ".csv":
                continue
            try:
                kind = detect(p.read_text(encoding="utf-8-sig", errors="replace")[:600])
            except ArchiveError:
                continue
            out.append({"name": p.name, "kind": kind, "date": _dated(p, kind) or "", "size": p.stat().st_size})
    return out


def load(name):
    p = DIR / Path(name).name
    if not p.is_file():
        raise FileNotFoundError("No archive file %s." % name)
    key = (str(p), p.stat().st_mtime)
    with _LOCK:
        if _CACHE.get("key") != key:
            _CACHE["key"], _CACHE["data"] = key, parse(p.read_text(encoding="utf-8-sig", errors="replace"))
        return _CACHE["data"]


def view(name, q="", sort="turnover", limit=50):
    d = load(name)
    rows, kind = d["rows"], d["kind"]
    out = {"kind": kind, "date": d["date"], "total": len(rows), "note": ""}
    q = (q or "").strip().upper()
    if kind == "bse_eq":
        if q:
            rows = [r for r in rows if q in r["name"].upper() or q == r["code"]]
        key = {"turnover": "turnover", "gain": "chg", "loss": "chg", "qty": "qty"}.get(sort, "turnover")
        rows = sorted(rows, key=lambda r: r[key], reverse=(sort != "loss"))
    elif kind == "bse_fo_legacy":
        if q:
            rows = [r for r in rows if q in r["sym"].upper()]
        rows = sorted(rows, key=lambda r: r["oi"], reverse=True)
        out["note"] = "Option closes are not in this file (its Close column is the underlying level). Option price shown is the day's open."
    else:
        if q:
            rows = [r for r in rows if q in r["sym"].upper()]
    out["rows"] = rows[:max(1, min(int(limit), 500))]
    out["shown"] = len(out["rows"])
    out["matched"] = len(rows)
    return out

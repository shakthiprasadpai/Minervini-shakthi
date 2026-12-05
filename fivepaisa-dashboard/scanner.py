"""Market scan: Minervini trend template over every NSE stock, RS rating computed locally, shortlist per cap bucket.

Data sources, tried in this order (the scan reports which one it used):
  1. LOCAL    NSE bhavcopy files already in the folder BHAVCOPY_DIR (default ./bhavcopy). Both the new
              BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv (also .zip) and sec_bhavdata_full_DDMMYYYY.csv are read.
  2. DOWNLOAD missing trading days are fetched from nsearchives.nseindia.com into that folder (once each).
  3. 5PAISA   per-stock daily candles from the broker, used for picks / watchlist.csv symbols the files do not
              cover, and for the whole scan when the folder holds fewer than ~210 trading days.

Cap buckets come from market-cap RANK (market cap = close x issue size from the NSE mcap file):
  Large 1-100, Mid 101-250, Small 251-500, Micro 501-1000, Nano 1001+   (override: SCAN_CAP_RANKS=100,250,500,1000)

Nothing here places orders. Pure standard library.
"""
import csv
import datetime as dt
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
import zipfile
from bisect import bisect_left
from pathlib import Path

import plan_levels

BASE = Path(__file__).parent
RESULT_PATH = BASE / "scan_results.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
      "Accept": "*/*", "Referer": "https://www.nseindia.com/"}
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def data_dir():
    return Path(os.getenv("BHAVCOPY_DIR") or BASE / "bhavcopy")


def cfg():
    """Scan settings from the environment (read each call so tests and the UI can change them)."""
    ranks = [int(x) for x in re.findall(r"\d+", os.getenv("SCAN_CAP_RANKS", "100,250,500,1000"))][:4]
    while len(ranks) < 4:
        ranks.append((100, 250, 500, 1000)[len(ranks)])
    return {
        "series": tuple(s.strip().upper() for s in os.getenv("SCAN_SERIES", "EQ").split(",") if s.strip()),
        "ranks": ranks,
        "min_price": float(os.getenv("SCAN_MIN_PRICE", "10")),
        "min_turnover": float(os.getenv("SCAN_MIN_TURNOVER", "5000000")),   # Rs, 20-day average traded value
        "rs_min_turnover": float(os.getenv("SCAN_RS_MIN_TURNOVER", "500000")),
        "min_rs": float(os.getenv("SCAN_MIN_RS", "70")),
        "per_bucket": int(os.getenv("SCAN_PER_BUCKET", "2")),
        "days_back": int(os.getenv("SCAN_DAYS_BACK", "420")),               # calendar days of history to keep
        "ipo_days": int(os.getenv("SCAN_IPO_DAYS", "365")),
        "min_days": int(os.getenv("SCAN_MIN_DAYS", "210")),                 # fewer trading days than this = no full-market scan
    }


# ----------------------------------------------------------------------------- reading files
def _f(x):
    try:
        s = str(x).strip().replace(",", "")
        return float(s) if s not in ("", "-", "nan", "None") else None
    except ValueError:
        return None


def _date(s):
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d-%m-%Y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s.title() if "%b" in fmt else s, fmt).date()
        except ValueError:
            continue
    return None


def _date_from_name(name):
    n = name.upper()
    m = re.search(r"BHAVCOPY_NSE_CM_0_0_0_(\d{8})_F_0000", n)
    if m:
        return _date(m.group(1))
    m = re.search(r"SEC_BHAVDATA_FULL_(\d{2})(\d{2})(\d{4})", n)
    if m:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    m = re.search(r"CM(\d{2})([A-Z]{3})(\d{4})BHAV", n)
    if m and m.group(2) in MONTHS:
        return dt.date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))
    return None


def _text(path):
    p = Path(path)
    raw = p.read_bytes()
    if p.suffix.lower() == ".zip" or raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            name = next((n for n in z.namelist() if n.lower().endswith(".csv")), z.namelist()[0])
            raw = z.read(name)
    return raw.decode("utf-8-sig", "replace")


def read_day(path, series=("EQ",)):
    """One bhavcopy file -> (date, rows). Row = dict(sym, name, token, o, h, l, c, prev, vol, val). Equity series only."""
    rdr = csv.DictReader(io.StringIO(_text(path)))
    rdr.fieldnames = [str(h).strip() for h in (rdr.fieldnames or [])]
    cols = set(rdr.fieldnames)
    rows, day = [], None
    for r in rdr:
        r = {k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if k}
        if "TckrSymb" in cols:                       # NSE UDiFF format
            if r.get("Sgmt", "CM") != "CM" or r.get("SctySrs") not in series:
                continue
            row = dict(sym=r["TckrSymb"], name=r.get("FinInstrmNm", ""), token=r.get("FinInstrmId"), o=_f(r.get("OpnPric")),
                       h=_f(r.get("HghPric")), l=_f(r.get("LwPric")), c=_f(r.get("ClsPric")), prev=_f(r.get("PrvsClsgPric")),
                       vol=_f(r.get("TtlTradgVol")), val=_f(r.get("TtlTrfVal")))
            day = day or _date(r.get("TradDt"))
        elif "CLOSE_PRICE" in cols:                  # sec_bhavdata_full
            if r.get("SERIES") not in series:
                continue
            lacs = _f(r.get("TURNOVER_LACS"))
            row = dict(sym=r["SYMBOL"], name="", token=None, o=_f(r.get("OPEN_PRICE")), h=_f(r.get("HIGH_PRICE")),
                       l=_f(r.get("LOW_PRICE")), c=_f(r.get("CLOSE_PRICE")), prev=_f(r.get("PREV_CLOSE")),
                       vol=_f(r.get("TTL_TRD_QNTY")), val=lacs * 1e5 if lacs is not None else None)
            day = day or _date(r.get("DATE1"))
        elif "TOTTRDQTY" in cols:                    # old cm...bhav.csv
            if r.get("SERIES") not in series:
                continue
            row = dict(sym=r["SYMBOL"], name="", token=None, o=_f(r.get("OPEN")), h=_f(r.get("HIGH")), l=_f(r.get("LOW")),
                       c=_f(r.get("CLOSE")), prev=_f(r.get("PREVCLOSE")), vol=_f(r.get("TOTTRDQTY")), val=_f(r.get("TOTTRDVAL")))
            day = day or _date(r.get("TIMESTAMP"))
        else:
            raise ValueError("Unrecognised bhavcopy format: %s" % Path(path).name)
        if row["c"] and row["h"] and row["l"]:
            rows.append(row)
    if day is None:
        day = _date_from_name(Path(path).name)
    return day, rows


def list_local(folder=None):
    """date -> file path. The new UDiFF file is preferred when a day exists in several formats."""
    folder = Path(folder or data_dir())
    found = {}
    if not folder.exists():
        return found
    for p in sorted(folder.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".csv", ".zip"):
            continue
        d = _date_from_name(p.name)
        if d is None:
            continue
        rank = 0 if "BHAVCOPY_NSE_CM" in p.name.upper() else 1
        if d not in found or rank < found[d][0]:
            found[d] = (rank, p)
    return {d: v[1] for d, v in found.items()}


# ----------------------------------------------------------------------------- downloading
def _get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _marks_path(folder):
    return Path(folder) / "_no_data_days.json"


def _load_marks(folder):
    try:
        return set(json.loads(_marks_path(folder).read_text()))
    except Exception:
        return set()


def download_day(day, folder=None, fetch=_get):
    """Fetch one day's UDiFF bhavcopy into the folder. Returns the path, or None when NSE has no file (holiday / not yet posted).
    Network problems raise OSError so the caller can stop instead of marking every day as a holiday."""
    folder = Path(folder or data_dir())
    folder.mkdir(parents=True, exist_ok=True)
    name = "BhavCopy_NSE_CM_0_0_0_%s_F_0000.csv" % day.strftime("%Y%m%d")
    url = "https://nsearchives.nseindia.com/content/cm/%s.zip" % name
    try:
        raw = fetch(url)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise OSError("HTTP %s from NSE" % e.code)
    except (urllib.error.URLError, TimeoutError) as e:
        raise OSError(str(e))
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            data = z.read(next(n for n in z.namelist() if n.lower().endswith(".csv")))
    except (zipfile.BadZipFile, StopIteration):
        return None
    out = folder / name
    out.write_bytes(data)
    return out


def download_mcap(folder=None, fetch=_get, today=None):
    """Newest mcapDDMMYYYY.csv (market cap + issue size) from the PR zip of the last few trading days."""
    folder = Path(folder or data_dir())
    today = today or dt.date.today()
    for back in range(0, 8):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        try:
            raw = fetch("https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR%s.zip" % d.strftime("%d%m%y"))
        except urllib.error.HTTPError:
            continue
        except (urllib.error.URLError, TimeoutError) as e:
            raise OSError(str(e))
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                name = next((n for n in z.namelist() if re.match(r"mcap\d+\.csv$", n, re.I)), None)
                if not name:
                    continue
                folder.mkdir(parents=True, exist_ok=True)
                out = folder / ("mcap%s.csv" % d.strftime("%d%m%Y"))
                out.write_bytes(z.read(name))
                return out
        except zipfile.BadZipFile:
            continue
    return None


def sync_local(folder=None, today=None, fetch=_get, max_downloads=None, pause=0.25, log=print):
    """Download bhavcopy days missing from the folder (weekdays only, back to SCAN_DAYS_BACK). Never re-asks for days NSE
    said it has no file for, unless the day is the last 3 (not posted yet)."""
    folder = Path(folder or data_dir())
    today = today or dt.date.today()
    have = set(list_local(folder))
    marks = _load_marks(folder)
    start = today - dt.timedelta(days=cfg()["days_back"])
    got, failed, offline, n = [], [], None, 0
    d = start
    while d <= today:
        iso = d.isoformat()
        if d.weekday() < 5 and d not in have and iso not in marks:
            if max_downloads is not None and n >= max_downloads:
                break
            n += 1
            try:
                p = download_day(d, folder, fetch)
            except OSError as e:
                offline = str(e)
                log("download stopped: %s" % e)
                break
            if p:
                got.append(iso)
                have.add(d)
            else:
                failed.append(iso)
                if (today - d).days > 3:
                    marks.add(iso)
            time.sleep(pause if fetch is _get else 0)
        d += dt.timedelta(days=1)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _marks_path(folder).write_text(json.dumps(sorted(marks)))
    except OSError:
        pass
    return {"downloaded": got, "no_file": failed, "offline": offline, "local_days": len(have)}


def load_issue_sizes(folder=None):
    """symbol -> issue size (shares) from the newest mcap file in the folder; cached in issue_sizes.json."""
    folder = Path(folder or data_dir())
    cache = folder / "issue_sizes.json"
    files = sorted(folder.glob("mcap*.csv"), key=lambda p: (_date_from_mcap(p.name) or dt.date.min, p.name))
    sizes = {}
    if cache.exists():
        try:
            sizes = json.loads(cache.read_text())
        except Exception:
            sizes = {}
    if files:
        newest = files[-1]
        rdr = csv.DictReader(io.StringIO(newest.read_text(encoding="utf-8-sig", errors="replace")))
        rdr.fieldnames = [str(h).strip() for h in (rdr.fieldnames or [])]
        fresh = {}
        for r in rdr:
            r = {k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if k}
            sym, ser, iss = r.get("Symbol"), r.get("Series"), _f(r.get("Issue Size"))
            if sym and ser == "EQ" and iss:
                fresh[sym] = iss
        if fresh:
            sizes.update(fresh)
            try:
                cache.write_text(json.dumps(sizes))
            except OSError:
                pass
    return sizes


def newest_mcap(folder=None):
    """Date of the newest mcapDDMMYYYY.csv in the folder, or None."""
    ds = [_date_from_mcap(p.name) for p in Path(folder or data_dir()).glob("mcap*.csv")]
    ds = [d for d in ds if d]
    return max(ds) if ds else None


def _date_from_mcap(name):
    m = re.search(r"mcap(\d{2})(\d{2})(\d{4})", name, re.I)
    return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None


# ----------------------------------------------------------------------------- dataset
def load_dataset(folder=None, series=None, days_back=None):
    """Read every local file inside the window and build per-symbol arrays, adjusted for splits and bonuses.
    The adjustment uses the exchange's own previous-close: when a day's previous close differs from the prior day's
    close by more than 1.5%, all earlier prices for that symbol are rescaled by the ratio. Only done when the two days
    are consecutive in the data, so a missing file is never mistaken for a corporate action."""
    c = cfg()
    series = series or c["series"]
    files = list_local(folder)
    if not files:
        return {"dates": [], "sym": {}, "names": {}, "tokens": {}, "gaps": 0}
    last = max(files)
    cutoff = last - dt.timedelta(days=days_back or c["days_back"])
    dates = sorted(d for d in files if d >= cutoff)
    idx = {d: i for i, d in enumerate(dates)}
    sym, names, tokens = {}, {}, {}
    for d in dates:
        try:
            day, rows = read_day(files[d], series)
        except Exception:
            continue
        for r in rows:
            s = sym.get(r["sym"])
            if s is None:
                s = sym[r["sym"]] = {"i": [], "o": [], "h": [], "l": [], "c": [], "v": [], "t": []}
            if s["i"] and r["prev"] and s["i"][-1] == idx[d] - 1 and s["c"][-1] > 0:
                ratio = r["prev"] / s["c"][-1]
                if abs(ratio - 1) > 0.015:
                    for k in ("o", "h", "l", "c"):
                        s[k] = [x * ratio if x is not None else None for x in s[k]]
            s["i"].append(idx[d])
            s["o"].append(r["o"] or r["c"])
            s["h"].append(r["h"])
            s["l"].append(r["l"])
            s["c"].append(r["c"])
            s["v"].append(r["vol"] or 0)
            s["t"].append(r["val"] or 0)
            if r["name"]:
                names[r["sym"]] = r["name"]
            if r["token"]:
                tokens[r["sym"]] = r["token"]
    gaps = 0
    for a, b in zip(dates, dates[1:]):
        gaps += max(0, sum(1 for k in range(1, (b - a).days) if (a + dt.timedelta(days=k)).weekday() < 5))
    return {"dates": dates, "sym": sym, "names": names, "tokens": tokens, "gaps": gaps}


def bars_of(ds, symbol, n=320):
    """Candles for plan_levels.indicators (oldest first)."""
    s = ds["sym"].get(symbol)
    if not s:
        return []
    k = max(0, len(s["c"]) - n)
    return [{"open": o, "high": h, "low": l, "close": c, "volume": v, "date": ds["dates"][i].isoformat()}
            for i, o, h, l, c, v in zip(s["i"][k:], s["o"][k:], s["h"][k:], s["l"][k:], s["c"][k:], s["v"][k:])]


# ----------------------------------------------------------------------------- maths
def returns(closes):
    """3, 6 and 12 month returns (63 / 126 / 252 sessions); None where there is not enough history."""
    n = len(closes)

    def r(k):
        return closes[-1] / closes[-1 - k] - 1 if n > k and closes[-1 - k] and closes[-1 - k] > 0 else None
    return r(63), r(126), r(252)


def rs_ratings(rets):
    """rets: symbol -> (r3, r6, r12). Returns symbol -> {"value", "p3", "p6", "p12"}.
    Each period becomes a 0-100 percentile against all symbols; rating = 40% 3m + 30% 6m + 30% 12m, clamped 1-99.
    A stock without 12 months of history is rated on the periods it has (weights rescaled), so a listing under 6 months old
    is rated on its 3-month return alone."""
    cols = [sorted(v[i] for v in rets.values() if v[i] is not None) for i in range(3)]
    w = (0.4, 0.3, 0.3)
    out = {}
    for s, v in rets.items():
        pct, ws = [None, None, None], 0.0
        for i in range(3):
            if v[i] is None or len(cols[i]) < 2:
                continue
            pct[i] = min(100.0, 100.0 * bisect_left(cols[i], v[i]) / (len(cols[i]) - 1))
            ws += w[i]
        if pct[0] is None:      # under 3 months of history: no rating
            continue
        score = sum(w[i] * pct[i] for i in range(3) if pct[i] is not None) / ws
        out[s] = {"value": max(1, min(99, int(round(score)))), "p3": round(pct[0], 1),
                  "p6": round(pct[1], 1) if pct[1] is not None else None,
                  "p12": round(pct[2], 1) if pct[2] is not None else None}
    return out


def cap_buckets(mcaps, ranks=None):
    """symbol -> Large / Mid / Small / Micro / Nano from market-cap rank."""
    r = ranks or cfg()["ranks"]
    out = {}
    for n, s in enumerate(sorted(mcaps, key=lambda k: -mcaps[k]), 1):
        out[s] = "Large" if n <= r[0] else "Mid" if n <= r[1] else "Small" if n <= r[2] else "Micro" if n <= r[3] else "Nano"
    return out


def _sma(v, n):
    return sum(v[-n:]) / n if len(v) >= n else None


def ipo_metrics(s):
    """Relaxed template for a recent listing (fewer than 200 sessions): returns metrics + pass/fail checks, or None."""
    c, h, l = s["c"], s["h"], s["l"]
    n = len(c)
    if n < 30:
        return None
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(n - 14, n)]
    ma = _sma(c, 50) or _sma(c, 20)
    hi, lo = max(h), min(l)
    m = {"close": c[-1], "hi52": hi, "lo52": lo, "sma50": _sma(c, 50), "sma150": None, "sma200": None, "sma200_prev": None,
         "atr": sum(trs) / 14, "bars": n}
    checks = {"above_ma": c[-1] > ma, "within_15pct_of_high": c[-1] / hi - 1 >= -0.15, "20pct_above_low": c[-1] / lo - 1 >= 0.20}
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in m.items()}, checks


# ----------------------------------------------------------------------------- the scan
def scan(folder=None, picks=(), fallback=None, asof=None, watch=()):
    """Run the full-market scan on local files. `picks` = symbols already in picks.json (evaluated too, even when
    they would not make the shortlist). `fallback(symbol)` returns broker candles for a symbol the files cannot cover.
    Returns the result dict that is also written to scan_results.json."""
    c = cfg()
    folder = Path(folder or data_dir())
    ds = load_dataset(folder)
    dates = ds["dates"]
    result = {"ran_at": dt.datetime.now().isoformat(timespec="seconds"), "source": "local", "mode": "market",
              "days": len(dates), "first": dates[0].isoformat() if dates else None, "last": dates[-1].isoformat() if dates else None,
              "gaps": ds["gaps"], "universe": 0, "passers": {}, "shortlist": {}, "ipo": [], "picks": {}, "no_cap": 0,
              "settings": {k: c[k] for k in ("min_rs", "per_bucket", "min_price", "min_turnover")}}
    if len(dates) < c["min_days"]:
        result["mode"] = "short-data"
        result["note"] = "Only %d trading days in %s; a full-market scan needs about %d. Run 'Download data' or copy more bhavcopy files in." % (len(dates), folder, c["min_days"])
    latest_i = len(dates) - 1
    sizes = load_issue_sizes(folder)
    active = {s: a for s, a in ds["sym"].items() if a["i"][-1] == latest_i}
    result["universe"] = len(active)
    result["asof"] = asof or (dates[-1].isoformat() if dates else None)

    # RS rating against every liquid active stock
    rets = {s: returns(a["c"]) for s, a in active.items()
            if len(a["c"]) > 63 and sum(a["t"][-20:]) / min(20, len(a["t"])) >= c["rs_min_turnover"]}
    rs = rs_ratings(rets) if len(rets) >= 100 else {}
    result["rs_universe"] = len(rets)

    mcaps = {s: active[s]["c"][-1] * sizes[s] for s in active if s in sizes}
    cap = cap_buckets(mcaps, c["ranks"]) if mcaps else {}
    result["no_cap"] = len(active) - len(cap)

    def item(sym, m, checks, ipo=False):
        a = ds["sym"][sym]
        avg_t = sum(a["t"][-20:]) / min(20, len(a["t"]))
        return {"symbol": sym, "name": ds["names"].get(sym, sym), "cap": cap.get(sym), "ipo": ipo,
                "token": ds["tokens"].get(sym), **{k: m[k] for k in ("close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev", "atr")},
                "rs": rs.get(sym), "mcap_cr": round(mcaps[sym] / 1e7) if sym in mcaps else None, "avg_turnover_cr": round(avg_t / 1e7, 2),
                "dist_high_pct": round((m["close"] / m["hi52"] - 1) * 100, 1), "bars": len(a["c"]),
                "failed": [k for k, v in checks.items() if not v]}

    passers = {k: [] for k in ("Large", "Mid", "Small", "Micro", "Nano")}
    ipos = []
    for sym, a in active.items():
        if a["c"][-1] < c["min_price"] or sum(a["t"][-20:]) / min(20, len(a["t"])) < c["min_turnover"]:
            continue
        r = rs.get(sym)
        if len(a["c"]) >= 200:
            try:
                m = plan_levels.indicators(bars_of(ds, sym, 300))
            except plan_levels.PlanError:
                continue
            chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"], m["sma200"], m["sma200_prev"])
            if all(chk.values()) and r and r["value"] >= c["min_rs"] and cap.get(sym):
                passers[cap[sym]].append(item(sym, m, chk))
        elif ds["dates"] and (ds["dates"][-1] - ds["dates"][a["i"][0]]).days <= c["ipo_days"] and a["i"][0] > 0 and len(dates) >= c["min_days"]:
            got = ipo_metrics(a)
            if got and all(got[1].values()) and r and r["value"] >= c["min_rs"] and cap.get(sym):
                ipos.append(item(sym, got[0], got[1], ipo=True))

    def order(x):
        return (-(x["rs"]["value"] if x["rs"] else 0), -x["dist_high_pct"], -x["avg_turnover_cr"])
    for k in passers:
        passers[k].sort(key=order)
    ipos.sort(key=order)
    result["passers"] = {k: len(v) for k, v in passers.items()}
    result["passers"]["IPO"] = len(ipos)
    result["candidates"] = {k: [x["symbol"] for x in v[:10]] for k, v in passers.items()}
    result["candidates"]["IPO"] = [x["symbol"] for x in ipos[:10]]
    result["_passers_full"] = {k: v[: max(6, c["per_bucket"] * 3)] for k, v in passers.items()}
    result["_passers_full"]["IPO"] = ipos[: max(6, c["per_bucket"] * 3)]

    if result["mode"] == "short-data" and fallback is not None:   # source 3: 5paisa candles for a hand-made watchlist
        for sym, bucket in watch:
            try:
                m = plan_levels.indicators(fallback(sym))
                chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"], m["sma200"], m["sma200_prev"])
            except Exception as e:
                result.setdefault("watch_errors", {})[sym] = str(e)[:100]
                continue
            if all(chk.values()) and bucket in passers:
                passers[bucket].append({"symbol": sym, "name": sym, "cap": bucket, "ipo": False, "token": None, **{k: m[k] for k in (
                    "close", "hi52", "lo52", "sma50", "sma150", "sma200", "sma200_prev", "atr")}, "rs": None, "mcap_cr": None,
                    "avg_turnover_cr": 0, "dist_high_pct": round((m["close"] / m["hi52"] - 1) * 100, 1), "bars": 0, "failed": []})
        result["source"] = "5paisa"
        for k in passers:
            passers[k].sort(key=order)
        result["passers"] = {k: len(v) for k, v in passers.items()}
        result["_passers_full"] = {k: v[: max(6, c["per_bucket"] * 3)] for k, v in passers.items()}
        result["_passers_full"]["IPO"] = []

    # How each current pick looks today (kept even when it is not on the shortlist)
    for sym in picks:
        sym = sym.upper()
        m = chk = None
        a = ds["sym"].get(sym)
        if a and a["i"][-1] == latest_i and len(a["c"]) >= 200:
            try:
                m = plan_levels.indicators(bars_of(ds, sym, 300))
                chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"], m["sma200"], m["sma200_prev"])
            except plan_levels.PlanError:
                m = None
        elif a and a["i"][-1] == latest_i:
            got = ipo_metrics(a)
            if got:
                m, chk = got
        src = "local"
        if m is None and fallback is not None:
            try:
                m = plan_levels.indicators(fallback(sym))
                chk = plan_levels.trend_template(m["close"], m["hi52"], m["lo52"], m["sma50"], m["sma150"], m["sma200"], m["sma200_prev"])
                src = "5paisa"
            except Exception as e:
                result["picks"][sym] = {"error": str(e)[:120]}
                continue
        if m is None:
            result["picks"][sym] = {"error": "no data in the files and no broker fallback"}
            continue
        result["picks"][sym] = {"source": src, "metrics": m, "failed": [k for k, v in (chk or {}).items() if not v],
                                "rs": rs.get(sym), "cap": cap.get(sym)}
    return result


def save(result):
    slim = {k: v for k, v in result.items() if k != "_passers_full"}
    tmp = RESULT_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(slim, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, RESULT_PATH)


def load_saved():
    try:
        return json.loads(RESULT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None

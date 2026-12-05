"""ATM / ITM / OTM strikes for F&O stock options (NSE and BSE) and a one-lot buy plan.

Strikes come from the 5paisa scrip master. For a CALL, ITM strikes are below the spot and OTM above it; for a PUT it is the
other way round. ATM is the listed strike nearest to the spot. Educational tool, not advice: confirm lot sizes and premiums.
"""
import datetime as dt
import re

NAME_RE = re.compile(r"^(?P<root>[A-Z0-9&\-]+)\s+(?P<d>\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\s+(?P<cp>CE|PE)\s+(?P<k>[\d.]+)\s*$")


def parse_contracts(df, exch, symbol):
    """Option contracts of one underlying from a scrip-master table: [{'expiry','cp','strike','scrip','lot'}]."""
    cols = {c.lower(): c for c in df.columns}
    if any(k not in cols for k in ("exch", "exchtype", "scripcode", "name")):
        return []
    m = df[(df[cols["exch"]] == exch) & (df[cols["exchtype"]] == "D")]
    sym = symbol.upper()
    lotc = cols.get("lotsize") or cols.get("lot")
    out = []
    for _, r in m[m[cols["name"]].astype(str).str.upper().str.startswith(sym + " ")].iterrows():
        g = NAME_RE.match(str(r[cols["name"]]).strip().upper().replace("  ", " "))
        if not g or g.group("root") != sym:
            continue
        try:
            d = dt.datetime.strptime(g.group("d").title(), "%d %b %Y").date().isoformat()
        except ValueError:
            continue
        out.append({"expiry": d, "cp": g.group("cp"), "strike": float(g.group("k")), "scrip": int(r[cols["scripcode"]]),
                    "lot": int(r[lotc]) if lotc and str(r[lotc]).replace(".", "").isdigit() else None})
    return out


def pick_expiry(contracts, today=None, min_days=1):
    today = today or dt.date.today()
    ex = sorted({c["expiry"] for c in contracts if (dt.date.fromisoformat(c["expiry"]) - today).days >= min_days})
    return ex[0] if ex else None


def levels(spot, strikes, cp, steps=2):
    """ATM plus `steps` ITM and OTM strikes on the listed ladder. Returns ordered list of {'label','strike'}."""
    ks = sorted(set(strikes))
    if not ks or not spot:
        return []
    i = min(range(len(ks)), key=lambda j: abs(ks[j] - spot))
    sgn = -1 if cp == "CE" else 1  # ITM direction: down for calls, up for puts
    out = []
    for n in range(steps, 0, -1):
        j = i + sgn * n
        if 0 <= j < len(ks):
            out.append({"label": "ITM%d" % n, "strike": ks[j]})
    out.append({"label": "ATM", "strike": ks[i]})
    for n in range(1, steps + 1):
        j = i - sgn * n
        if 0 <= j < len(ks):
            out.append({"label": "OTM%d" % n, "strike": ks[j]})
    return out


def plan(contracts, spot, expiry=None, cp="CE", steps=2, today=None):
    expiry = expiry or pick_expiry(contracts, today)
    rows = [c for c in contracts if c["expiry"] == expiry and c["cp"] == cp]
    if not rows:
        raise LookupError("No %s options for expiry %s" % (cp, expiry))
    by = {c["strike"]: c for c in rows}
    lv = levels(spot, by.keys(), cp, steps)
    step = None
    ks = sorted(by)
    if len(ks) > 1:
        gaps = sorted(b - a for a, b in zip(ks, ks[1:]))
        step = gaps[len(gaps) // 2]
    out = []
    for l in lv:
        c = by[l["strike"]]
        intrinsic = max(0.0, spot - c["strike"]) if cp == "CE" else max(0.0, c["strike"] - spot)
        out.append({**l, "scrip": c["scrip"], "lot": c["lot"], "intrinsic": round(intrinsic, 2),
                    "money": "ATM" if l["label"] == "ATM" else "ITM" if l["label"].startswith("ITM") else "OTM"})
    return {"spot": spot, "expiry": expiry, "cp": cp, "step": step, "expiries": sorted({c["expiry"] for c in contracts}), "levels": out}


# ---- ladder from a pasted option chain (copied from the 5paisa / broker option-chain page)
import re as _re

_LTP = _re.compile(r"^(\d[\d,]*\.\d+)\s*([+-]\d[\d,]*\.\d+)%$")
_STRIKE = _re.compile(r"^\d{1,3}(?:,\d{3})+$|^\d{3,6}$")


def parse_chain_text(text):
    """Return {underlying, strikes: {strike: {"ce": ltp, "pe": ltp}}} from pasted chain text.
    Layout per row: call LTP (with % change), strike on its own line, put LTP (with % change)."""
    lines = [l.strip() for l in str(text).splitlines() if l.strip()]
    under = None
    for l in lines[:3]:
        if "FUT" in l.upper():
            nums = _re.findall(r"\d[\d,]*\.\d+", l)
            if nums:
                under = float(nums[0].replace(",", ""))
    spot = None
    for l in lines:
        m = _re.search(r"SPOT\s*:?\s*(\d[\d,]*(?:\.\d+)?)", l, _re.I)
        if m:
            spot = float(m.group(1).replace(",", ""))
    ltps = [(i, float(m.group(1).replace(",", ""))) for i, l in enumerate(lines) if (m := _LTP.match(l))]
    strikes = [(i, float(l.replace(",", ""))) for i, l in enumerate(lines) if _STRIKE.match(l)]
    out, prev = {}, -1
    for i, k in strikes:
        ce = next((v for j, v in reversed(ltps) if prev < j < i), None)
        pe = next((v for j, v in ltps if j > i), None)
        out[k] = {"ce": ce, "pe": pe}
        prev = i
    return {"underlying": under, "spot": spot, "strikes": out}


def ladder_from_chain(text, lot=None, spot=None, steps=2):
    ch = parse_chain_text(text)
    fut = ch["underlying"]
    spot = spot or ch.get("spot") or fut
    if not spot or not ch["strikes"]:
        raise ValueError("Could not read the underlying price or strikes from the pasted chain")
    res = {"spot": spot, "future": fut, "lot": lot, "CE": [], "PE": []}
    for cp in ("CE", "PE"):
        for l in levels(spot, ch["strikes"].keys(), cp, steps):
            p = ch["strikes"][l["strike"]]["ce" if cp == "CE" else "pe"]
            res[cp].append({**l, "premium": p, "cost_per_lot": round(p * lot, 2) if p and lot else None})
    return res

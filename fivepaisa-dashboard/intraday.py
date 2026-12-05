"""Intraday read of one stock from 5-minute candles: VWAP, opening range, relative volume, long setup.

Pure functions, no network. Candles are dicts {"date": "YYYY-MM-DD HH:MM:SS", open, high, low, close, volume},
oldest first, as broker.intraday() returns them. The newest session in the data is the one analysed (so after
the close it reads the day that just ended)."""

import os

try:
    STOP_CAP = max(0.0026, float(os.getenv('STOP_CAP_PCT', '0.5')) / 100.0)  # percent below entry; default 0.5
except ValueError:
    STOP_CAP = 0.005

TICK = 0.05


def _tick_up(x):
    return round(-(-x // TICK) * TICK, 2)


def _tick_dn(x):
    return round((x // TICK) * TICK, 2)


def analyze(bars, interval_min=5, orb_minutes=15, today=None):
    days = {}
    for b in bars:
        days.setdefault(str(b["date"])[:10], []).append(b)
    if not days:
        return None
    dates = sorted(days)
    d = dates[-1]
    cur = days[d]
    prev_bars = days[dates[-2]] if len(dates) > 1 else []
    n_orb = max(1, orb_minutes // interval_min)
    if len(cur) < n_orb:
        return {"date": d, "stale": bool(today and d != today), "bars": len(cur), "state": "forming",
                "signal": "Wait", "reason": "Opening range still forming"}
    orh = max(b["high"] for b in cur[:n_orb])
    orl = min(b["low"] for b in cur[:n_orb])
    pv = sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in cur)
    vol = sum(b["volume"] for b in cur)
    vwap = pv / vol if vol else cur[-1]["close"]
    last = cur[-1]["close"]
    prev_close = prev_bars[-1]["close"] if prev_bars else None
    # relative volume: volume so far against the same number of bars on up to four earlier sessions
    hist = [sum(b["volume"] for b in days[x][:len(cur)]) for x in dates[-5:-1] if len(days[x]) >= len(cur)]
    base = sum(hist) / len(hist) if hist else 0
    rvol = round(vol / base, 2) if base else None
    trs = []
    for i, b in enumerate(cur):
        pc = cur[i - 1]["close"] if i else (prev_close if prev_close is not None else b["open"])
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    atr = sum(trs[-14:]) / len(trs[-14:])
    k, e10 = 2.0 / 11, None  # 10-period EMA of the 5-minute closes, running across the earlier sessions in the data
    for i, b in enumerate(bars):
        c = b["close"]
        if i == 9:
            e10 = sum(x["close"] for x in bars[:10]) / 10
        elif i >= 10:
            e10 = c * k + e10 * (1 - k)
    k20, e20 = 2.0 / 21, None  # 20-period EMA of the 5-minute closes, same method as the 10 EMA
    for i, b in enumerate(bars):
        c = b["close"]
        if i == 19:
            e20 = sum(x["close"] for x in bars[:20]) / 20
        elif i >= 20:
            e20 = c * k20 + e20 * (1 - k20)
    above_ema = None if e10 is None else last > e10
    state = "above_orh" if last > orh else "below_orl" if last < orl else "inside"
    above_vwap = last > vwap
    strong_vol = rvol is None or rvol >= 1.2
    if state == "above_orh" and above_vwap and strong_vol and above_ema is False:
        signal, why = "Watch", "Breakout on volume, but price is below the 10 EMA"
    elif state == "above_orh" and above_vwap and strong_vol:
        signal, why = "Long", "Above the opening-range high, VWAP and 10 EMA on strong volume"
    elif state == "above_orh" and above_vwap:
        signal, why = "Watch", "Above the opening range, but volume is not confirming"
    elif state == "inside" and above_vwap:
        signal, why = "Watch", "Inside the opening range, above VWAP: wait for a break of the high"
    elif state == "below_orl" or (state == "inside" and not above_vwap):
        signal, why = "Avoid", "Below VWAP or the opening-range low"
    else:
        signal, why = "Wait", "No clear setup"
    # Short side, mirrored: below the opening-range low, VWAP and 10 EMA on strong volume. Information only, no order is sent for it.
    below_vwap = last < vwap
    below_ema = None if e10 is None else last < e10
    if state == "below_orl" and below_vwap and strong_vol and below_ema is not False:
        sshort, swhy = "Short", "Below the opening-range low, VWAP and 10 EMA on strong volume"
    elif state == "below_orl" and below_vwap:
        sshort, swhy = "Watch short", "Below the opening range and VWAP, but volume or the 10 EMA is not confirming"
    elif state == "inside" and below_vwap:
        sshort, swhy = "Watch short", "Inside the opening range, below VWAP: wait for a break of the low"
    else:
        sshort, swhy = None, ""
    s_entry = _tick_dn(min(orl, last) if state == "below_orl" else orl)
    s_stop = _tick_up(max(min(orh, s_entry + 2 * atr, s_entry * (1 + STOP_CAP)), s_entry * 1.0025))
    s_risk = round(s_stop - s_entry, 2)
    entry = _tick_up(max(orh, last) if state == "above_orh" else orh)
    stop = max(orl, entry - 2 * atr, entry * (1 - STOP_CAP))  # ATR stop, but never more than STOP_CAP below entry
    stop = _tick_up(min(stop, entry * 0.9975))
    risk = round(entry - stop, 2)
    return {"date": d, "stale": bool(today and d != today), "bars": len(cur), "last": round(last, 2),
            "vwap": round(vwap, 2), "ema10": round(e10, 2) if e10 is not None else None, "ema20": round(e20, 2) if e20 is not None else None, "above_ema20": None if e20 is None else last > e20, "above_ema": above_ema, "orh": round(orh, 2), "orl": round(orl, 2), "state": state, "rvol": rvol,
            "day_pct": round((last / prev_close - 1) * 100, 2) if prev_close else None,
            "gap_pct": round((cur[0]["open"] / prev_close - 1) * 100, 2) if prev_close else None,
            "atr": round(atr, 2), "signal": signal, "reason": why, "entry": entry, "stop": stop,
            "t1": round(entry + risk, 2), "t2": round(entry + 2 * risk, 2),
            "risk_pct": round(risk / entry * 100, 2),
            "short_signal": sshort, "short_reason": swhy, "s_entry": s_entry, "s_stop": s_stop,
            "s_t1": round(s_entry - s_risk, 2), "s_t2": round(s_entry - 2 * s_risk, 2),
            "s_risk_pct": round(s_risk / s_entry * 100, 2) if s_entry else None}

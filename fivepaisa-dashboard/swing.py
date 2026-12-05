"""Swing read of one stock from daily candles, the daily twin of intraday.py.

Pure functions, no network. `bars` are dicts {"d","o","h","l","c","v"}, oldest first (the Desk chart payload).
Long  = close above the previous 20-day high, above the 10 and 20 EMA and the 50-day average, on volume pace of 1.5x the 50-day average.
Short = the mirror image (information only, no order is sent for it).
Entry / stop / targets: entry at the 20-day high, stop 2 ATR below, capped at SWING_STOP_CAP_PCT (1%) under entry, T1 = 2R, T2 = 3R."""

import os

TICK = 0.05
try:
    STOP_CAP = max(0.0026, float(os.getenv('SWING_STOP_CAP_PCT', '1.0')) / 100.0)  # percent below entry; default 1.0
except ValueError:
    STOP_CAP = 0.01

try:
    ATR_STOP = max(0.5, float(os.getenv('SWING_ATR_STOP', '3')))
    ATR_TARGET = max(0.25, float(os.getenv('SWING_ATR_TARGET', '1.5')))
except ValueError:
    ATR_STOP, ATR_TARGET = 3.0, 1.5


def _up(x):
    return round(-(-x // TICK) * TICK, 2)


def _dn(x):
    return round((x // TICK) * TICK, 2)


def _ema(vals, n):
    if len(vals) < n:
        return None
    e = sum(vals[:n]) / n
    k = 2.0 / (n + 1)
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def analyze(bars, vol_frac=1.0, stop_cap=None):
    """vol_frac < 1 while today's session is still running: the day's volume so far is compared with that share of an average day."""
    cap = STOP_CAP if stop_cap is None else stop_cap
    n = len(bars)
    if n < 60:
        return None
    c = [float(b["c"]) for b in bars]
    h = [float(b["h"]) for b in bars]
    l = [float(b["l"]) for b in bars]
    v = [float(b.get("v") or 0) for b in bars]
    last, prev = c[-1], c[-2]
    e10, e20 = _ema(c, 10), _ema(c, 20)
    ma50 = sum(c[-50:]) / 50
    hh20, ll20 = max(h[-21:-1]), min(l[-21:-1])
    avg = sum(v[-51:-1]) / 50
    rvol = round(v[-1] / (avg * max(0.1, min(1.0, vol_frac))), 2) if avg else None
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(n - 14, n)]
    atr = sum(trs) / 14
    strong = rvol is None or rvol >= 1.5
    rng = h[-1] - l[-1]
    close_pos = round((last - l[-1]) / rng, 2) if rng > 0 else 0.5  # 1.0 = closed on the high of the day
    up_trend = last > e20 and last > ma50 and last > e10
    dn_trend = last < e20 and last < ma50 and last < e10
    state = "above_hh20" if last > hh20 else "below_ll20" if last < ll20 else "inside"
    near_hi = hh20 > 0 and last >= hh20 * 0.97
    if state == "above_hh20" and up_trend and strong:
        signal, why = "Long", "Closed above the 20-day high, above the 10 and 20 EMA and the 50-day average, on strong volume"
    elif state == "above_hh20" and up_trend:
        signal, why = "Watch", "Above the 20-day high in an uptrend, but volume is not confirming"
    elif state == "above_hh20":
        signal, why = "Watch", "Above the 20-day high, but below the 10 EMA, 20 EMA or 50-day average"
    elif state == "inside" and last > e20 and last > ma50 and near_hi:
        signal, why = "Watch", "Within 3%% of the 20-day high in an uptrend: wait for a break of %.2f" % hh20
    elif last < ma50 or state == "below_ll20":
        signal, why = "Avoid", "Below the 50-day average or the 20-day low"
    else:
        signal, why = "Wait", "No clear setup"
    if state == "below_ll20" and dn_trend and strong:
        sshort, swhy = "Short", "Closed below the 20-day low, below the 10 and 20 EMA and the 50-day average, on strong volume"
    elif state == "below_ll20" and dn_trend:
        sshort, swhy = "Watch short", "Below the 20-day low in a downtrend, but volume is not confirming"
    elif dn_trend and last <= ll20 * 1.03:
        sshort, swhy = "Watch short", "Within 3% of the 20-day low in a downtrend"
    else:
        sshort, swhy = None, ""
    entry = _up(max(hh20, last) if state == "above_hh20" else hh20)
    stop = _up(min(max(entry - 2 * atr, entry * (1 - cap)), entry * 0.9975))
    risk = round(entry - stop, 2)
    a_stop = _dn(entry - ATR_STOP * atr)  # wide-stop plan: tested better than the capped stop, still unproven
    a_t1 = _up(entry + ATR_TARGET * atr)
    s_entry = _dn(min(ll20, last) if state == "below_ll20" else ll20)
    s_stop = _up(max(min(s_entry + 2 * atr, s_entry * (1 + cap)), s_entry * 1.0025))
    s_risk = round(s_stop - s_entry, 2)
    return {"date": str(bars[-1]["d"])[:10], "last": round(last, 2), "day_pct": round((last / prev - 1) * 100, 2) if prev else None,
            "ema10": round(e10, 2), "above_ema": last > e10, "ema20": round(e20, 2), "above_ema20": last > e20,
            "ma50": round(ma50, 2), "above_ma50": last > ma50, "hh20": round(hh20, 2), "ll20": round(ll20, 2), "state": state,
            "rvol": rvol, "close_pos": close_pos, "atr": round(atr, 2), "signal": signal, "reason": why, "entry": entry, "stop": stop,
            "t1": round(entry + 2 * risk, 2), "t2": round(entry + 3 * risk, 2), "risk_pct": round(risk / entry * 100, 2),
            "atr_stop": a_stop, "atr_t1": a_t1, "atr_risk_pct": round((entry - a_stop) / entry * 100, 2) if entry else None,
            "short_signal": sshort, "short_reason": swhy, "s_entry": s_entry, "s_stop": s_stop,
            "s_t1": round(s_entry - 2 * s_risk, 2), "s_t2": round(s_entry - 3 * s_risk, 2)}

"""Back test of the swing scan rules on daily candles. Pure functions, no network.

Signal: swing.analyze says Long on the close of day D.  Entry: day D+1, a buy at the entry price if that day trades up to it
and opens no more than 0.5% above it (the app's no-chase rule).  Exit: stop, or T1 (2R), whichever the day reaches first; when one
candle touches both, the stop is assumed to come first (the harsh assumption).  A gap below the stop exits at the open.
  mode "day":  the app as it runs today, flat at the close of the entry day (rules expire at 15:10).
  mode "hold": the same stop and target, but held up to `hold_max` days, then sold at the close.
Costs are charged as a flat percentage of the trade value, both ways together."""
import swing


def _trade(bars, i, r, mode, hold_max, cost_pct):
    """Entry on day i+1. Returns a trade dict or None when the entry is never reached."""
    d = bars[i + 1]
    entry, stop, t1 = r["entry"], r["stop"], r["t1"]
    o, h = float(d["o"]), float(d["h"])
    if h < entry or o > entry * 1.005:
        return None
    fill = max(o, entry)
    if fill <= stop:
        return None
    last_day = i + 1 if mode == "day" else min(len(bars) - 1, i + hold_max)
    exit_px, why, j = None, "time", i + 1
    for j in range(i + 1, last_day + 1):
        b = bars[j]
        lo, hi, op = float(b["l"]), float(b["h"]), float(b["o"])
        if j > i + 1 and op <= stop:
            exit_px, why = op, "gap stop"; break
        if lo <= stop:
            exit_px, why = stop, "stop"; break
        if hi >= t1:
            exit_px, why = t1, "target"; break
    if exit_px is None:
        exit_px = float(bars[last_day]["c"]); j = last_day
    risk = fill - stop
    pct = (exit_px / fill - 1) * 100 - cost_pct
    return {"date": str(d["d"])[:10], "fill": round(fill, 2), "exit": round(exit_px, 2), "why": why, "days": j - i,
            "pct": round(pct, 3), "r": round((exit_px - fill) / risk - cost_pct / 100 * fill / risk, 3)}


def run_symbol(bars, caps, modes=("day", "hold"), hold_max=10, cost_pct=0.2):
    """{(cap, mode): [trades]} for one stock. `caps` are fractions, e.g. 0.01 for a 1% stop."""
    out = {(c, m): [] for c in caps for m in modes}
    busy = {k: -1 for k in out}
    for i in range(60, len(bars) - 1):
        probe = swing.analyze(bars[:i + 1], 1.0, stop_cap=max(caps))
        if not probe or probe["signal"] != "Long":
            continue
        for c in caps:
            r = swing.analyze(bars[:i + 1], 1.0, stop_cap=c)
            for m in modes:
                k = (c, m)
                if i <= busy[k]:
                    continue
                t = _trade(bars, i, r, m, hold_max, cost_pct)
                if t:
                    t["signal_idx"] = i
                    out[k].append(t)
                    busy[k] = i + t["days"]
    return out


def summarize(trades):
    n = len(trades)
    if not n:
        return {"trades": 0}
    w = [t for t in trades if t["pct"] > 0]
    ls = [t for t in trades if t["pct"] <= 0]
    gp, gl = sum(t["pct"] for t in w), -sum(t["pct"] for t in ls)
    streak = cur = 0
    for t in sorted(trades, key=lambda x: x["date"]):
        cur = cur + 1 if t["pct"] <= 0 else 0
        streak = max(streak, cur)
    return {"trades": n, "win_pct": round(len(w) / n * 100, 1), "avg_pct": round(sum(t["pct"] for t in trades) / n, 3),
            "avg_r": round(sum(t["r"] for t in trades) / n, 3), "profit_factor": round(gp / gl, 2) if gl else None,
            "avg_win_pct": round(gp / len(w), 2) if w else 0, "avg_loss_pct": round(-gl / len(ls), 2) if ls else 0,
            "worst_pct": round(min(t["pct"] for t in trades), 2), "max_losing_streak": streak,
            "stopped_pct": round(sum(1 for t in trades if "stop" in t["why"]) / n * 100, 1),
            "target_pct": round(sum(1 for t in trades if t["why"] == "target") / n * 100, 1),
            "avg_days": round(sum(t["days"] for t in trades) / n, 1)}


def run(bars_by_symbol, caps=(0.005, 0.01, 0.02, 0.03, 0.05), hold_max=10, cost_pct=0.2):
    agg, per = {}, {}
    for sym, bars in bars_by_symbol.items():
        res = run_symbol(bars, caps, hold_max=hold_max, cost_pct=cost_pct)
        for k, tr in res.items():
            agg.setdefault(k, []).extend(dict(t, symbol=sym) for t in tr)
        per[sym] = sum(len(v) for k, v in res.items() if k[1] == "day" and k[0] == caps[0])
    rows = [{"stop_cap_pct": round(c * 100, 2), "mode": m, **summarize(tr)} for (c, m), tr in agg.items()]
    return {"rows": rows, "symbols": len(bars_by_symbol), "signals_by_symbol": per,
            "days_covered": max((len(b) for b in bars_by_symbol.values()), default=0)}


# --- Intraday proxy: the 5-minute scan itself cannot be replayed from daily candles, so this tests its daily-bar stand-in ---
def _ema_series(vals, n):
    k, e, out = 2.0 / (n + 1), None, []
    for i, v in enumerate(vals):
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def run_intraday(bars_by_symbol, stops=(0.5, 1.0), targets=(1, 2), cost_pct=0.1):
    """Entry when the day trades through the previous day's high (stand-in for the opening-range high), exit by the close.
    Two entry filters: A = previous close above the 20 EMA; B = A plus a previous close in the top quarter of its range on 1.5x volume.
    When one candle touches both stop and target the order is unknowable, so both extremes are reported (stop first / target first)."""
    acc = {}
    for bars in bars_by_symbol.values():
        o = [float(x["o"]) for x in bars]; h = [float(x["h"]) for x in bars]; l = [float(x["l"]) for x in bars]
        c = [float(x["c"]) for x in bars]; v = [float(x.get("v") or 0) for x in bars]
        e20 = _ema_series(c, 20)
        for i in range(60, len(bars) - 1):
            j = i + 1
            avg = sum(v[i - 50:i]) / 50
            if avg <= 0 or c[i] <= e20[i] or h[j] < h[i]:
                continue
            rng = h[i] - l[i]
            strong = rng > 0 and (c[i] - l[i]) / rng >= 0.75 and v[i] / avg >= 1.5
            fill = max(o[j], h[i])
            for filt in ("A", "B"):
                if filt == "B" and not strong:
                    continue
                for sp in stops:
                    risk = fill * sp / 100.0
                    stop = fill - risk
                    for tg in targets:
                        tgt = fill + tg * risk
                        for tie in ("stop", "target"):
                            if o[j] <= stop:
                                r = (o[j] / fill - 1) * 100
                            else:
                                hs, ht = l[j] <= stop, h[j] >= tgt
                                if hs and ht:
                                    r = -sp if tie == "stop" else tg * sp
                                elif hs:
                                    r = -sp
                                elif ht:
                                    r = tg * sp
                                else:
                                    r = (c[j] / fill - 1) * 100
                            acc.setdefault((filt, sp, tg, tie), []).append(r - cost_pct)
    names = {"A": "Prior-high break, above 20 EMA", "B": "A plus strong prior close and RVol 1.5x"}
    rows = []
    for (filt, sp, tg, tie), xs in sorted(acc.items()):
        w = [x for x in xs if x > 0]
        gl = -sum(x for x in xs if x <= 0)
        rows.append({"entry": names[filt], "stop_pct": sp, "target_r": tg, "tie": "Stop first" if tie == "stop" else "Target first", "trades": len(xs),
                     "win_pct": round(len(w) / len(xs) * 100, 1), "avg_pct": round(sum(xs) / len(xs), 3),
                     "profit_factor": round(sum(w) / gl, 2) if gl else None})
    return {"rows": rows, "symbols": len(bars_by_symbol), "days_covered": max((len(b) for b in bars_by_symbol.values()), default=0)}

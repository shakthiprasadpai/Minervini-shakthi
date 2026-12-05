"""Turn a stock's daily numbers into a Minervini-style trade plan (long only).

Pure functions, no I/O. Rules (same ones used for the hand-made picks):
  breakout : buy just above the 52-week high (0.5% above, or 0.3 ATR if larger)
             stop  = 1.5 ATR below entry, but never inside the last close's 0.5 ATR
             T1 = entry + 2R, T2 = entry + 3R           (intraday: 1.3R / 2.3R)
  pullback : limit buy near the 50DMA/support, 0.9 ATR below the close, stop 1.2 ATR below that
"""


class PlanError(ValueError):
    pass


def _r2(x, tick=0.05):
    return round(round(x / tick) * tick, 2)


def trend_template(close, hi52, lo52, sma50, sma150, sma200, sma200_prev=None):
    """The 7 non-RS Minervini checks. Missing sma150 / sma200_prev count as failed, not as passed."""
    def ok(c):
        try:
            return bool(c)
        except TypeError:
            return False
    s150 = sma150 or 0
    return {
        "above_50": ok(close > sma50), "above_150": ok(s150 and close > s150), "above_200": ok(close > sma200),
        "50>150>200": ok(s150 and sma50 > s150 > sma200), "30pct_above_low": ok(close / lo52 - 1 >= 0.30),
        "within_25pct_of_high": ok(close / hi52 - 1 >= -0.25),
        "200dma_rising": ok(sma200_prev and sma200 > sma200_prev),
    }


def plan_from_metrics(close, hi52, lo52, atr, sma50=None, mode="Swing", tick=0.05):
    for n, v in (("close", close), ("hi52", hi52), ("lo52", lo52), ("atr", atr)):
        if v is None or float(v) <= 0:
            raise PlanError("%s must be a positive number" % n)
    close, hi52, lo52, atr = float(close), float(hi52), float(lo52), float(atr)
    if hi52 < close or lo52 > close:
        raise PlanError("52-week range must contain the close")
    intraday = str(mode).lower().startswith("intra")
    r1, r2 = (1.3, 2.3) if intraday else (2.0, 3.0)
    stop_atr = 0.7 if intraday else 1.5

    be = _r2(hi52 + max(hi52 * 0.005, 0.3 * atr), tick)
    bs = _r2(be - stop_atr * atr, tick)
    br = be - bs
    breakout = {"label": "Breakout above %s high" % hi52, "entry": be, "stop": bs,
                "t1": _r2(be + r1 * br, tick), "t2": _r2(be + r2 * br, tick), "order_type": "STOP_ENTRY"}

    pe = _r2(min(close, hi52) - 0.9 * atr, tick)
    if sma50:
        pe = max(pe, _r2(float(sma50) * 1.02, tick)) if float(sma50) * 1.02 < close else pe
    ps_ = _r2(pe - 1.2 * atr, tick)
    pr = pe - ps_
    pullback = {"label": "Pullback buy near %s" % pe, "entry": pe, "stop": ps_,
                "t1": _r2(pe + r1 * pr, tick), "t2": _r2(pe + r2 * pr, tick), "order_type": "LIMIT"}
    for p in (breakout, pullback):
        if not (0 < p["stop"] < p["entry"] < p["t1"] <= p["t2"]):
            raise PlanError("ATR is too large for this price to give a valid plan")
    return {"breakout": breakout, "pullback": pullback}


def _sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def indicators(bars):
    """bars: daily candles oldest-first, each {"high","low","close"} (open/volume optional).
    Returns close, hi52, lo52, sma50/150/200, sma200_prev (the 200DMA 21 trading days ago) and atr (14-day average true range).
    Needs at least 200 bars: with less, a 200DMA would be a guess."""
    bars = [b for b in bars if b.get("close") and b.get("high") and b.get("low")]
    if len(bars) < 200:
        raise PlanError("Only %d daily candles; at least 200 are needed for the 200DMA" % len(bars))
    closes = [float(b["close"]) for b in bars]
    year = bars[-252:]
    trs = []
    for i in range(len(bars) - 14, len(bars)):
        h, l, pc = float(bars[i]["high"]), float(bars[i]["low"]), closes[i - 1]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = {"close": closes[-1], "hi52": max(float(b["high"]) for b in year), "lo52": min(float(b["low"]) for b in year),
           "sma50": _sma(closes, 50), "sma150": _sma(closes, 150), "sma200": _sma(closes, 200),
           "atr": sum(trs) / 14}
    out["sma200_prev"] = _sma(closes[:-21], 200) if len(closes) >= 221 else None
    return {k: (round(v, 2) if v is not None else None) for k, v in out.items()}

"""Chart-pattern detection on daily candles.

Input is `bars`, oldest first, each {"date","open","high","low","close","volume"} (what broker.history returns).
Patterns follow the Get Together Finance chart-pattern guide (head and shoulders, double top/bottom, cup and handle,
flags and pennants, rectangle, triangles, wedges, rounding bottom, candlesticks). That guide gives no stop or target
rules, so the usual conventions are used here:

  trigger  the breakout level (neckline, rim, top of the base, upper trendline)
  stop     the other side of the pattern (handle low, second low, bottom of the base, lower trendline)
  target   measured move: trigger plus the pattern height (flags: plus the pole)

Only price shape is checked. Volume is reported (vol_x = recent volume / 50-day average) and a breakout on under
1.5x is flagged weak, as in the guide. Detection is a screening aid, not a signal: look at the chart before trading.
Bearish patterns are warnings for open positions, never trade ideas.
"""
import math

VOL_OK_X = 1.5  # breakout volume needed, times the 50-day average


# ----------------------------------------------------------------------------- helpers
def _arrays(bars):
    return {
        "d": [str(b["date"])[:10] for b in bars],
        "o": [float(b["open"]) for b in bars],
        "h": [float(b["high"]) for b in bars],
        "l": [float(b["low"]) for b in bars],
        "c": [float(b["close"]) for b in bars],
        "v": [float(b.get("volume") or 0) for b in bars],
    }


def _sma_last(v, n):
    return sum(v[-n:]) / n if len(v) >= n else None


def _fit(xs, ys):
    """Least-squares line: returns (slope, intercept)."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0, my
    s = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    return s, my - s * mx


def _pivots(vals, k, high=True):
    """Swing points: a bar that is the extreme of the k bars on each side. Returns [(index, value)]."""
    out = []
    for i in range(k, len(vals) - k):
        w = vals[i - k:i + k + 1]
        v = vals[i]
        if high and v == max(w) and v > max(vals[i - k:i]):
            out.append((i, v))
        elif not high and v == min(w) and v < min(vals[i - k:i]):
            out.append((i, v))
    return out


def _up_state(c, trig):
    """Where price is against a bullish trigger. None when it is too far below to matter."""
    if c > trig * 1.05:
        return "extended"
    if c > trig:
        return "breakout"
    if c >= trig * 0.92:
        return "forming"
    return None


def _pat(pid, name, bias, state, trigger, stop, target, lines, start, end, note=""):
    return {
        "id": pid, "name": name, "bias": bias, "state": state,
        "trigger": round(trigger, 2), "stop": round(stop, 2) if stop is not None else None,
        "target": round(target, 2) if target is not None else None,
        "lines": [[int(a), round(b, 2), int(c), round(d, 2), lab] for a, b, c, d, lab in lines],
        "start": int(start), "end": int(end), "note": note,
    }


def _quad(ys):
    """Fit y = a x^2 + b x + c on x in [0,1]. Returns (a, b, c, r2)."""
    n = len(ys)
    xs = [i / (n - 1) for i in range(n)]
    s = lambda p: sum(x ** p for x in xs)
    t = lambda p: sum((x ** p) * y for x, y in zip(xs, ys))
    m = [[s(4), s(3), s(2), t(2)], [s(3), s(2), s(1), t(1)], [s(2), s(1), float(n), t(0)]]
    for i in range(3):
        p = max(range(i, 3), key=lambda r: abs(m[r][i]))
        if abs(m[p][i]) < 1e-12:
            return None
        m[i], m[p] = m[p], m[i]
        for r in range(3):
            if r != i:
                f = m[r][i] / m[i][i]
                m[r] = [m[r][j] - f * m[i][j] for j in range(4)]
    a, b, c = (m[i][3] / m[i][i] for i in range(3))
    mean = sum(ys) / n
    sst = sum((y - mean) ** 2 for y in ys)
    sse = sum((y - (a * x * x + b * x + c)) ** 2 for x, y in zip(xs, ys))
    return a, b, c, (1 - sse / sst) if sst else 0.0


# ----------------------------------------------------------------------------- bullish base patterns
def cup_handle(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 70:
        return None
    ma50 = _sma_last(c, 50)
    if ma50 and c[-1] < ma50 * 0.97:
        return None
    best = None
    for i, hv in _pivots(h, 5, True):
        if not (n - 160 <= i <= n - 35):
            continue
        if min(l[max(0, i - 80):i + 1]) * 1.30 > hv:  # a cup needs a prior advance of 30%
            continue
        rng = range(i + 3, n - 4)
        if not len(rng):
            continue
        lo_i = min(rng, key=lambda j: l[j])
        bot = l[lo_i]
        depth = (hv - bot) / hv
        if not (0.12 <= depth <= 0.45) or lo_i - i < 12:
            continue
        seg = range(lo_i + 5, n)
        if not len(seg):
            continue
        r = max(seg, key=lambda j: h[j])
        if r - lo_i < 8 or not (hv * 0.93 <= h[r] <= hv * 1.05):
            continue
        hlen = n - 1 - r
        if hlen < 3 or hlen > 25:
            continue
        hl = min(l[r:])
        hd = (h[r] - hl) / h[r]
        if hd > min(0.15, depth * 0.55) or hl < bot + 0.5 * (h[r] - bot):
            continue
        zone = bot + 0.4 * (hv - bot)  # a U has time spent low; a V does not
        if sum(1 for j in range(i, r + 1) if c[j] <= zone) / (r - i + 1) < 0.12:
            continue
        trig = max(h[r:])
        st = _up_state(c[-1], trig)
        if not st:
            continue
        cand = (r - i, _pat("cup_handle", "Cup and handle", "bullish", st, trig, hl, trig + (hv - bot),
                            [(i, hv, r, h[r], "Rim"), (r, hl, n - 1, hl, "Handle low")], i, n - 1,
                            "Cup %.0f%% deep, handle %.0f%%" % (depth * 100, hd * 100)))
        if best is None or cand[0] > best[0]:
            best = cand
    return best[1] if best else None


def double_bottom(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 50:
        return None
    pl = [p for p in _pivots(l, 4, False) if p[0] >= n - 100]
    for x in range(len(pl) - 1, 0, -1):
        (a, la), (bb, lb) = pl[x - 1], pl[x]
        if not (10 <= bb - a <= 60) or abs(lb - la) / la > 0.04:
            continue
        peak = max(h[a:bb + 1])
        low = min(la, lb)
        if (peak - low) / peak < 0.10 or c[-1] <= lb:
            continue
        if max(h[max(0, a - 60):a + 1]) < la * 1.15:  # needs a decline into the first low
            continue
        st = _up_state(c[-1], peak)
        if not st:
            continue
        return _pat("double_bottom", "Double bottom", "bullish", st, peak, lb * 0.995, peak + (peak - low),
                    [(a, peak, n - 1, peak, "Neckline")], a, bb, "Lows %.2f and %.2f" % (la, lb))
    return None


def inverse_hs(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 60:
        return None
    pl = [p for p in _pivots(l, 4, False) if p[0] >= n - 130]
    for tail in (pl[-3:], pl[-4:-1]):
        if len(tail) < 3:
            continue
        (a, la), (hd, lh), (r, lr) = tail
        if min(hd - a, r - hd) < 6 or lh >= min(la, lr) * 0.97 or abs(la - lr) / max(la, lr) > 0.10:
            continue
        if max(h[max(0, a - 60):a + 1]) < la * 1.12:  # needs a decline into the left shoulder
            continue
        p1 = max(range(a, hd + 1), key=lambda j: h[j])
        p2 = max(range(hd, r + 1), key=lambda j: h[j])
        m = (h[p2] - h[p1]) / (p2 - p1) if p2 != p1 else 0.0
        neck = h[p2] + m * (n - 1 - p2)
        height = h[p1] + m * (hd - p1) - lh
        if height / neck < 0.05 or c[-1] <= lr:
            continue
        st = _up_state(c[-1], neck)
        if not st:
            continue
        return _pat("inverse_hs", "Inverse head and shoulders", "bullish", st, neck, lr * 0.995, neck + height,
                    [(p1, h[p1], n - 1, neck, "Neckline")], a, r, "Head %.2f, shoulders %.2f / %.2f" % (lh, la, lr))
    return None


def flag_pennant(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 40:
        return None
    best = None
    for m in range(5, 21):
        e = n - 1 - m                      # last bar of the pole
        s = min(range(max(0, e - 20), e - 4), key=lambda j: l[j]) if e - 4 > max(0, e - 20) else None
        if s is None:
            continue
        top = max(h[s:e + 1])
        pole = top - l[s]
        if pole / l[s] < 0.15:
            continue
        ch, cl = max(h[e + 1:]), min(l[e + 1:])
        if cl < l[s] + 0.5 * pole or ch > top * 1.02 or (ch - cl) > 0.5 * pole:
            continue
        xs = list(range(m))
        sh, _ = _fit(xs, h[e + 1:])
        sl, _ = _fit(xs, l[e + 1:])
        w0, w1 = h[e + 1] - l[e + 1], h[-1] - l[-1]
        pennant = (sl > 0 and sh < 0) or (w0 > 0 and w1 < 0.6 * w0)
        flag = sh <= 0.002 * c[-1] and sl <= 0.002 * c[-1] and not pennant
        if not (pennant or flag):
            continue
        st = _up_state(c[-1], ch)
        if not st:
            continue
        name = "Pennant" if pennant else "Bull flag"
        cand = (pole / l[s], _pat("pennant" if pennant else "bull_flag", name, "bullish", st, ch, cl, ch + pole,
                                  [(e + 1, ch, n - 1, ch, "Flag high"), (e + 1, cl, n - 1, cl, "Flag low")], s, n - 1,
                                  "Pole +%.0f%% in %d bars, %d-bar consolidation" % (pole / l[s] * 100, e - s, m)))
        if best is None or cand[0] > best[0]:
            best = cand
    return best[1] if best else None


def flat_base(b):
    """Rectangle: sideways between two horizontal levels. Bullish when the stock is in a Stage 2 uptrend."""
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    ma50, ma200 = _sma_last(c, 50), _sma_last(c, 200)
    if ma50 is None or ma200 is None or not (c[-1] > ma50 > ma200):  # SEPA: a base only counts in a Stage 2 uptrend
        return None
    for m, maxrange in ((60, 0.12), (45, 0.12), (30, 0.10)):
        if n < m + 5:
            continue
        top, bot = max(h[-m:]), min(l[-m:])
        if (top - bot) / top > maxrange or c[-1] < bot + 0.75 * (top - bot):
            continue
        if sum(1 for _, v in _pivots(h[-m:], 2, True) if v >= top * 0.98) < 2:  # the top has to be tested twice
            continue
        st = _up_state(c[-1], top)
        if not st:
            continue
        return _pat("flat_base", "Rectangle / flat base", "bullish", st, top, bot, top + (top - bot),
                    [(n - m, top, n - 1, top, "Top"), (n - m, bot, n - 1, bot, "Bottom")], n - m, n - 1,
                    "%d bars, %.0f%% range, Stage 2" % (m, (top - bot) / top * 100))
    return None


def vcp(b):
    """Minervini volatility contraction pattern: Stage 2 uptrend, then 2-4 pullbacks, each shallower than the last, ending tight.
    trigger = high of the final contraction (the pivot), stop = its low, target = pivot plus the final contraction's height."""
    h, l, c, v = b["h"], b["l"], b["c"], b["v"]
    n = len(c)
    ma50, ma150, ma200 = _sma_last(c, 50), _sma_last(c, 150), _sma_last(c, 200)
    if None in (ma50, ma150, ma200) or not (c[-1] > ma50 > ma150 > ma200):  # Trend Template: Stage 2 only
        return None
    old200 = _sma_last(c[:-20], 200) if n >= 220 else None
    if old200 is not None and ma200 <= old200:  # the 200-day has to be rising
        return None
    s = max(0, n - 110)
    hp = [(i + s, x) for i, x in _pivots(h[s:], 3, True)]
    if len(hp) < 2:
        return None
    segs = []  # (high idx, high, low idx, low, depth)
    for k, (i, hi) in enumerate(hp):
        j = hp[k + 1][0] if k + 1 < len(hp) else n
        lows = l[i:j]
        li = i + lows.index(min(lows))
        segs.append((i, hi, li, l[li], (hi - l[li]) / hi))
    chain = [segs[-1]]
    for sg in reversed(segs[:-1]):  # walk back while each earlier pullback is at least as deep as the next
        if len(chain) < 4 and sg[4] >= chain[0][4] * 0.95 and sg[1] >= chain[0][1] * 0.9:
            chain.insert(0, sg)
        else:
            break
    if len(chain) < 2:
        return None
    first, last = chain[0], chain[-1]
    if first[4] < 0.06 or last[4] > 0.10 or last[4] > first[4] * 0.7:
        return None
    pivot, stop = last[1], last[3]
    if (pivot - stop) / pivot > 0.12:
        return None
    st = _up_state(c[-1], pivot)
    if not st:
        return None
    avg50 = sum(v[-53:-3]) / 50 if len(v) >= 53 else None
    seg_v = v[last[0]:]
    dry = bool(avg50 and seg_v and sum(seg_v) / len(seg_v) < avg50 * 0.85)
    lines = [(sg[0], sg[1], sg[2], sg[3], "T%d -%.0f%%" % (k + 1, sg[4] * 100)) for k, sg in enumerate(chain)]
    lines.append((last[0], pivot, n - 1, pivot, "Pivot"))
    lines.append((last[2], stop, n - 1, stop, "VCP stop"))
    note = "%d contractions %s, volume %s" % (len(chain), " > ".join("%.0f%%" % (sg[4] * 100) for sg in chain), "drying up" if dry else "not dry yet")
    q = _pat("vcp", "VCP", "bullish", st, pivot, stop, pivot + (pivot - stop), lines, chain[0][0], n - 1, note)
    q["contractions"] = [round(sg[4] * 100, 1) for sg in chain]
    q["vol_dry"] = dry
    return q


def rounding_bottom(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    best = None
    for m in (100, 70):
        if n < m + 5:
            continue
        ys = c[-m:]
        q = _quad(ys)
        if not q:
            continue
        a, bq, _, r2 = q
        vx = -bq / (2 * a) if a else 0
        rim_n = max(5, m // 6)
        rim = max(h[-m:-m + rim_n])
        bot = min(ys)
        if a <= 0 or not (0.3 <= vx <= 0.7) or r2 < 0.75 or not (0.10 <= (rim - bot) / rim <= 0.50):
            continue
        if c[-1] < bot + 0.6 * (rim - bot):
            continue
        st = _up_state(c[-1], rim)
        if not st:
            continue
        cand = (r2, _pat("rounding_bottom", "Rounding bottom", "bullish", st, rim, min(l[-30:]), rim + (rim - bot),
                         [(n - m, rim, n - 1, rim, "Prior high")], n - m, n - 1, "Fit R2 %.2f" % r2))
        if best is None or cand[0] > best[0]:
            best = cand
    return best[1] if best else None


def triangles(b):
    """Symmetrical triangle (neutral), falling wedge (bullish), rising wedge (bearish): two converging trendlines."""
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 60:
        return None
    W = min(80, n)
    off = n - W
    ph, pl = _pivots(h[off:], 3, True), _pivots(l[off:], 3, False)
    if len(ph) < 2 or len(pl) < 2:
        return None
    sh, ih = _fit([i for i, _ in ph], [v for _, v in ph])
    sl, il = _fit([i for i, _ in pl], [v for _, v in pl])
    up, lo = (lambda i: ih + sh * i), (lambda i: il + sl * i)
    i0 = min(ph[0][0], pl[0][0])
    w0, w1 = up(i0) - lo(i0), up(W - 1) - lo(W - 1)
    if w0 <= 0 or w1 <= 0 or w1 > 0.7 * w0:
        return None
    err = [abs(v - up(i)) / v for i, v in ph] + [abs(v - lo(i)) / v for i, v in pl]
    if sum(err) / len(err) > 0.025:
        return None
    price = c[-1]
    if not (lo(W - 1) * 0.97 <= price <= up(W - 1) * 1.05):
        return None
    nh, nl = sh / price, sl / price
    lines = [(off + i0, up(i0), n - 1, up(W - 1), "Upper trendline"), (off + i0, lo(i0), n - 1, lo(W - 1), "Lower trendline")]
    if nh < -0.0003 and nl > 0.0003:
        st = _up_state(price, up(W - 1))
        if st:
            return _pat("sym_triangle", "Symmetrical triangle", "neutral", st, up(W - 1), lo(W - 1), up(W - 1) + w0, lines, off + i0, n - 1,
                        "Direction unknown until it breaks; wait for volume")
    elif nh < -0.0003 and nl < 0.0001 and nl > nh:
        st = _up_state(price, up(W - 1))
        if st:
            return _pat("falling_wedge", "Falling wedge", "bullish", st, up(W - 1), pl[-1][1] * 0.995, up(W - 1) + w0, lines, off + i0, n - 1)
    elif nl > 0.0003 and nh > -0.0001 and nl > nh:
        return _pat("rising_wedge", "Rising wedge", "bearish", "broken" if price < lo(W - 1) else "forming",
                    lo(W - 1), None, None, lines, off + i0, n - 1, "Bearish: a close below the lower line confirms")
    return None


def right_triangles(b):
    """Ascending triangle (bullish: flat top, rising lows) and descending triangle (bearish: flat bottom, falling highs)."""
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 50:
        return None
    W = min(60, n)
    off = n - W
    ph, pl = _pivots(h[off:], 3, True), _pivots(l[off:], 3, False)
    if len(ph) < 2 or len(pl) < 2:
        return None
    price = c[-1]
    top, bot = max(v for _, v in ph), min(v for _, v in pl)
    flat_top = sum(1 for _, v in ph if v >= top * 0.985) >= 2
    flat_bot = sum(1 for _, v in pl if v <= bot * 1.015) >= 2
    sl, il = _fit([i for i, _ in pl], [v for _, v in pl])
    sh, ih = _fit([i for i, _ in ph], [v for _, v in ph])
    if flat_top and sl / price > 0.0005 and pl[-1][1] > pl[0][1] * 1.01:
        st = _up_state(price, top)
        if st:
            lines = [(off, top, n - 1, top, "Flat top"), (off + pl[0][0], pl[0][1], n - 1, il + sl * (W - 1), "Rising lows")]
            return _pat("asc_triangle", "Ascending triangle", "bullish", st, top, pl[-1][1] * 0.995, top + (top - pl[0][1]), lines, off + pl[0][0], n - 1,
                        "Flat top %.2f, higher lows; wants to break up on volume" % top)
    if flat_bot and sh / price < -0.0005 and ph[-1][1] < ph[0][1] * 0.99 and price >= bot * 0.97:
        lines = [(off, bot, n - 1, bot, "Flat bottom"), (off + ph[0][0], ph[0][1], n - 1, ih + sh * (W - 1), "Falling highs")]
        return _pat("desc_triangle", "Descending triangle", "bearish", "broken" if price < bot else "forming", bot, None, None, lines, off + ph[0][0], n - 1,
                    "Bearish: a close below %.2f confirms" % bot)
    return None


# ----------------------------------------------------------------------------- bearish warnings
def double_top(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 50:
        return None
    ph = [p for p in _pivots(h, 4, True) if p[0] >= n - 100]
    for x in range(len(ph) - 1, 0, -1):
        (a, ha), (bb, hb) = ph[x - 1], ph[x]
        if not (10 <= bb - a <= 60) or abs(hb - ha) / ha > 0.03:
            continue
        trough = min(l[a:bb + 1])
        if (min(ha, hb) - trough) / min(ha, hb) < 0.08 or c[-1] > trough * 1.05:
            continue
        if min(l[max(0, a - 60):a + 1]) * 1.15 > ha:  # needs an advance into the first peak
            continue
        return _pat("double_top", "Double top", "bearish", "broken" if c[-1] < trough else "forming", trough, None, None,
                    [(a, trough, n - 1, trough, "Support")], a, bb, "Peaks %.2f and %.2f" % (ha, hb))
    return None


def head_shoulders(b):
    h, l, c = b["h"], b["l"], b["c"]
    n = len(c)
    if n < 60:
        return None
    ph = [p for p in _pivots(h, 4, True) if p[0] >= n - 130]
    for tail in (ph[-3:], ph[-4:-1]):
        if len(tail) < 3:
            continue
        (a, ha), (hd, hh), (r, hr) = tail
        if min(hd - a, r - hd) < 6 or hh <= max(ha, hr) * 1.03 or abs(ha - hr) / max(ha, hr) > 0.08:
            continue
        if min(l[max(0, a - 60):a + 1]) * 1.15 > ha:  # needs an advance into the left shoulder
            continue
        t1 = min(range(a, hd + 1), key=lambda j: l[j])
        t2 = min(range(hd, r + 1), key=lambda j: l[j])
        m = (l[t2] - l[t1]) / (t2 - t1) if t2 != t1 else 0.0
        neck = l[t2] + m * (n - 1 - t2)
        if c[-1] > neck * 1.05:
            continue
        return _pat("head_shoulders", "Head and shoulders", "bearish", "broken" if c[-1] < neck else "forming", neck, None, None,
                    [(t1, l[t1], n - 1, neck, "Neckline")], a, r, "Head %.2f, shoulders %.2f / %.2f" % (hh, ha, hr))
    return None


# ----------------------------------------------------------------------------- candlesticks (last two bars)
def candles(b):
    o, h, l, c, d = b["o"], b["h"], b["l"], b["c"], b["d"]
    n = len(c)
    out = []
    if n < 12:
        return out
    sma10 = sum(c[-11:-1]) / 10

    def one(i, down, up):
        body, rng = abs(c[i] - o[i]), h[i] - l[i]
        if rng <= 0:
            return
        lw, uw = min(o[i], c[i]) - l[i], h[i] - max(o[i], c[i])
        if body <= 0.35 * rng and lw >= 2 * body and uw <= 0.5 * body + 0.1 * rng and down:
            out.append({"date": d[i], "name": "Hammer", "bias": "bullish", "note": "After a decline"})
        elif body <= 0.35 * rng and uw >= 2 * body and lw <= 0.5 * body + 0.1 * rng and up:
            out.append({"date": d[i], "name": "Shooting star", "bias": "bearish", "note": "After a rise"})
        elif body <= 0.1 * rng:
            out.append({"date": d[i], "name": "Doji", "bias": "neutral", "note": "Indecision"})

    def two(i):
        pb, cb = abs(c[i - 1] - o[i - 1]), abs(c[i] - o[i])
        if c[i - 1] < o[i - 1] and c[i] > o[i] and o[i] <= c[i - 1] and c[i] >= o[i - 1] and cb > pb and c[i - 1] < sma10:
            out.append({"date": d[i], "name": "Bullish engulfing", "bias": "bullish", "note": "After a decline"})
        if c[i - 1] > o[i - 1] and c[i] < o[i] and o[i] >= c[i - 1] and c[i] <= o[i - 1] and cb > pb and c[i - 1] > sma10:
            out.append({"date": d[i], "name": "Bearish engulfing", "bias": "bearish", "note": "After a rise"})

    def three(i):
        a, m, z = i - 2, i - 1, i
        ba, bm, bz = abs(c[a] - o[a]), abs(c[m] - o[m]), abs(c[z] - o[z])
        if c[a] < o[a] and ba > 2 * bm and max(o[m], c[m]) < c[a] and c[z] > o[z] and c[z] > (o[a] + c[a]) / 2 and bz > bm:
            out.append({"date": d[i], "name": "Morning star", "bias": "bullish", "note": "Three-candle reversal"})
        if c[a] > o[a] and ba > 2 * bm and min(o[m], c[m]) > c[a] and c[z] < o[z] and c[z] < (o[a] + c[a]) / 2 and bz > bm:
            out.append({"date": d[i], "name": "Evening star", "bias": "bearish", "note": "Three-candle reversal"})

    for i in (n - 2, n - 1):
        down, up = c[i - 1] < sma10, c[i - 1] > sma10
        one(i, down, up)
        two(i)
        three(i)
    return out


def minor_trend(b):
    """Minor trend change bars from the guide: key reversal, inside range, outside range, mid-range close. Latest bar only."""
    o, h, l, c, v, d = b["o"], b["h"], b["l"], b["c"], b["v"], b["d"]
    n = len(c)
    out = []
    if n < 6:
        return out
    i = n - 1
    rng = h[i] - l[i]
    avg = sum(v[-51:-1]) / len(v[-51:-1]) if len(v) > 5 else 0
    hv = " on %.1fx volume" % (v[i] / avg) if avg and v[i] > 1.5 * avg else ""
    if h[i - 3] < h[i - 2] < h[i - 1] < h[i] and c[i] < c[i - 1]:
        out.append({"date": d[i], "name": "Key reversal (top)", "bias": "bearish", "note": "New high, lower close after three higher highs%s: may end the up move" % hv})
    elif l[i - 3] > l[i - 2] > l[i - 1] > l[i] and c[i] > c[i - 1]:
        out.append({"date": d[i], "name": "Key reversal (bottom)", "bias": "bullish", "note": "New low, higher close after three lower lows%s: may end the down move" % hv})
    elif h[i] <= h[i - 1] and l[i] >= l[i - 1]:
        out.append({"date": d[i], "name": "Inside range", "bias": "neutral", "note": "Contained in the previous bar: energy building, momentum may shift"})
    elif h[i] > h[i - 1] and l[i] < l[i - 1]:
        out.append({"date": d[i], "name": "Outside range", "bias": "neutral", "note": "Wide swing beyond both ends of the previous bar"})
    if rng > 0 and abs(c[i] - (h[i] + l[i]) / 2) <= 0.1 * rng:
        out.append({"date": d[i], "name": "Mid-range close", "bias": "neutral", "note": "Trend was not dominant into the close: a move against it is likely"})
    return out


def gaps(b):
    """Gap types from the guide on the last three daily bars: breakaway, runaway (measuring), exhaustion. Common gaps are ignored."""
    h, l, c, v, d = b["h"], b["l"], b["c"], b["v"], b["d"]
    n = len(c)
    out = []
    if n < 60:
        return out
    ma50 = sum(c[-50:]) / 50
    avg = sum(v[-53:-3]) / 50
    for i in range(n - 3, n):
        up = l[i] > h[i - 1] * 1.005
        dn = h[i] < l[i - 1] * 0.995
        if not (up or dn):
            continue
        pre = slice(i - 15, i)
        tight = (max(h[pre]) - min(l[pre])) / min(l[pre]) < 0.12
        run20 = c[i - 1] / c[i - 21] - 1
        run10 = c[i - 1] / c[i - 11] - 1
        heavy = bool(avg and v[i] > 2 * avg)
        size = (l[i] / h[i - 1] - 1) * 100 if up else (h[i] / l[i - 1] - 1) * 100
        if up and run20 > 0.20 and heavy:
            out.append({"date": d[i], "name": "Exhaustion gap up", "bias": "bearish", "note": "%.1f%% gap after a +%.0f%% run on heavy volume: the move may be finished" % (size, run20 * 100)})
        elif dn and run20 < -0.20 and heavy:
            out.append({"date": d[i], "name": "Exhaustion gap down", "bias": "bullish", "note": "%.1f%% gap after a %.0f%% fall on heavy volume: selling may be finished" % (size, run20 * 100)})
        elif up and tight and c[i] > max(h[pre]):
            out.append({"date": d[i], "name": "Breakaway gap up", "bias": "bullish", "note": "%.1f%% gap out of a tight range: a new move may be starting" % size})
        elif dn and tight and c[i] < min(l[pre]):
            out.append({"date": d[i], "name": "Breakaway gap down", "bias": "bearish", "note": "%.1f%% gap out of a tight range: a new down move may be starting" % size})
        elif up and c[i - 1] > ma50 and run10 >= 0.06:
            out.append({"date": d[i], "name": "Runaway gap up", "bias": "bullish", "note": "%.1f%% gap mid-trend: often about half-way; a fill means the trend is weakening" % size})
        elif dn and c[i - 1] < ma50 and run10 <= -0.06:
            out.append({"date": d[i], "name": "Runaway gap down", "bias": "bearish", "note": "%.1f%% gap mid-trend: often about half-way" % size})
    return out


# ----------------------------------------------------------------------------- entry point
def _fresh(p, c):
    """Drop what is not actionable: a breakout that is already old or stretched, a bearish break long past."""
    if p["state"] == "extended":
        return False
    t, run = p["trigger"], 0
    if p["state"] == "breakout":
        for x in reversed(c):
            if x > t:
                run += 1
            else:
                break
        p["days_above"] = run
        return run <= 5
    if p["state"] == "broken":
        for x in reversed(c):
            if x < t:
                run += 1
            else:
                break
        return run <= 10
    return True


_ORDER = {"breakout": 0, "forming": 1, "extended": 2, "broken": 3}


def detect(bars, fns=None, extras=True):
    """Returns {"patterns": [...], "candles": [...]}. Never raises: a failing detector is skipped."""
    out = {"patterns": [], "candles": []}
    try:
        b = _arrays(bars)
    except Exception:
        return out
    if len(b["c"]) < 40:  # too short for shapes, but candlesticks only need a few bars
        try:
            out["candles"] = candles(b)
        except Exception:
            pass
        return out
    pats = []
    c = b["c"]
    for fn in (fns or (vcp, cup_handle, double_bottom, inverse_hs, flag_pennant, flat_base, rounding_bottom, triangles, right_triangles, double_top, head_shoulders)):
        try:
            p = fn(b)
        except Exception:
            p = None
        if p and _fresh(p, c):
            pats.append(p)
    v = b["v"]
    avg = sum(v[-53:-3]) / 50 if len(v) >= 53 else None
    for p in pats:
        recent = max(v[-3:]) if p["state"] in ("breakout", "extended") else v[-1]
        p["vol_x"] = round(recent / avg, 2) if avg else None
        p["vol_ok"] = bool(avg and recent / avg >= VOL_OK_X)
    pats.sort(key=lambda p: (p["bias"] == "bearish", _ORDER.get(p["state"], 9)))
    out["patterns"] = pats[:9]
    if extras:
        for fn in (candles, minor_trend, gaps):
            try:
                out["candles"] += fn(b)
            except Exception:
                pass
    return out


def detect_intraday(bars, window=120, K=6.0, lines=False):
    """The same shape detectors on 5-minute candles. Prices are stretched K times around the window's first close so the
    percentage thresholds written for daily charts apply, then levels are mapped back. Daily-only detectors (VCP, cup, flat
    base, rounding bottom: they need moving averages of daily closes) are left out. Returns a short list for the scan table."""
    w = bars[-window:]
    if len(w) < 40:
        return []
    m = float(w[0]["close"])
    f = lambda x: m + K * (float(x) - m)
    g = lambda y: round(m + (y - m) / K, 2)
    tb = [{"date": b["date"], "open": f(b["open"]), "high": f(b["high"]), "low": f(b["low"]), "close": f(b["close"]), "volume": b.get("volume") or 0} for b in w]
    found = detect(tb, fns=(double_bottom, inverse_hs, flag_pennant, triangles, right_triangles, double_top, head_shoulders), extras=False)["patterns"]
    out = []
    for q in found:
        if q["state"] == "extended":
            continue
        out.append({"id": q["id"], "name": q["name"], "bias": q["bias"], "state": q["state"], "trigger": g(q["trigger"]),
                    "stop": g(q["stop"]) if q["stop"] is not None else None, "target": g(q["target"]) if q["target"] is not None else None,
                    "vol_x": q.get("vol_x"), "vol_ok": q.get("vol_ok")})
        if lines:  # drawn on a chart: x indexes are into `bars`, prices mapped back
            start = len(bars) - len(w)
            out[-1]["lines"] = [[x0 + start, g(y0), x1 + start, g(y1), lab] for x0, y0, x1, y1, lab in q["lines"]]
    return out[:3]

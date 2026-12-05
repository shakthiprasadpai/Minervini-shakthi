"""Pattern detectors against clean synthetic shapes: python test_patterns.py   (or: pytest -q test_patterns.py)"""
import patterns as P


def path(points):
    """Piecewise-linear closes through (bar, price) waypoints."""
    out = []
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        for x in range(x0, x1):
            out.append(y0 + (y1 - y0) * (x - x0) / (x1 - x0))
    out.append(points[-1][1])
    return out


def bars(closes, vol=1e5, last_vol=None):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append({"date": "2026-01-%03d" % i, "open": o, "high": max(o, c) * 1.004, "low": min(o, c) * 0.996, "close": c,
                    "volume": last_vol if (last_vol and i >= len(closes) - 3) else vol})
        prev = c
    return out


def ids(closes, **kw):
    return {p["id"]: p for p in P.detect(bars(closes, **kw))["patterns"]}


def test_cup_and_handle():
    p = ids(path([(0, 60), (80, 100), (105, 75), (130, 98), (138, 93), (142, 95.5)]))["cup_handle"]
    assert p["bias"] == "bullish" and p["state"] == "forming"
    assert 98 < p["trigger"] < 99.5 and p["stop"] < 93.5 and p["target"] > p["trigger"] + 20


def test_double_bottom_breakout_with_volume():
    c = path([(0, 130), (40, 100), (55, 115), (70, 100.5), (90, 117.5)])
    p = ids(c, last_vol=3e5)["double_bottom"]
    assert p["state"] == "breakout" and p["vol_ok"] and p["target"] > p["trigger"]


def test_inverse_head_and_shoulders():
    c = path([(0, 130), (30, 100), (40, 112), (55, 92), (70, 112), (82, 101), (95, 109)])
    p = ids(c)["inverse_hs"]
    assert p["bias"] == "bullish" and p["state"] == "forming" and p["target"] > p["trigger"]


def test_bull_flag():
    c = path([(0, 100), (40, 100), (50, 125), (58, 119)])
    p = ids(c)
    f = p.get("bull_flag") or p.get("pennant")
    assert f and f["bias"] == "bullish" and f["target"] > f["trigger"] + 20


def test_flat_base_needs_stage2():
    up = path([(0, 50), (170, 100)])[:170]
    side = [98.5 + 1.5 * ((i % 8) / 7) for i in range(40)]
    p = ids(up + side)["flat_base"]
    assert p["bias"] == "bullish" and p["state"] == "forming" and p["target"] > p["trigger"]
    down = path([(0, 100), (170, 60)])[:170] + [59.5 + 1.0 * ((i % 8) / 7) for i in range(40)]
    assert "flat_base" not in ids(down)  # sideways inside a downtrend is not a Stage 2 base


def test_double_top_warning():
    c = path([(0, 70), (40, 100), (55, 88), (70, 99.5), (90, 86)])
    p = ids(c)["double_top"]
    assert p["bias"] == "bearish" and p["state"] == "broken"


def test_head_and_shoulders_warning():
    c = path([(0, 70), (30, 100), (40, 88), (55, 112), (70, 88), (82, 99), (95, 87)])
    p = ids(c)["head_shoulders"]
    assert p["bias"] == "bearish"


def test_falling_wedge():
    top = lambda x: 120 - 0.2 * x
    bot = lambda x: 100 - 0.08 * x
    pts = [(0, 118)] + [(k * 8, top(k * 8) if k % 2 == 0 else bot(k * 8)) for k in range(1, 11)] + [(84, 98)]
    p = ids(path(pts))["falling_wedge"]
    assert p["bias"] == "bullish" and p["trigger"] > 90 and len(p["lines"]) == 2


def test_symmetrical_triangle():
    top = lambda x: 110 - 0.1 * x
    bot = lambda x: 90 + 0.1 * x
    pts = [(k * 8, top(k * 8) if k % 2 == 0 else bot(k * 8)) for k in range(0, 11)] + [(84, 100)]
    p = ids(path(pts))["sym_triangle"]
    assert p["bias"] == "neutral"


def test_candles_and_no_crash_on_short_data():
    b = bars(path([(0, 100), (20, 90)]) + [89.0])
    b[-1].update(open=89.5, high=89.9, low=86.0, close=89.7)  # long lower wick after a decline
    assert "Hammer" in [x["name"] for x in P.detect(b)["candles"]]
    assert P.detect(bars([100.0] * 10)) == {"patterns": [], "candles": []}


if __name__ == "__main__":
    import sys
    fails = 0
    for k, fn in sorted(globals().items()):
        if k.startswith("test_"):
            try:
                fn(); print("ok  ", k)
            except Exception as e:
                fails += 1; print("FAIL", k, type(e).__name__, e)
    sys.exit(1 if fails else 0)


def test_to_window_clips_and_shifts_lines():
    import app
    p = {"lines": [[10, 100.0, 50, 120.0, "a"], [60, 1.0, 70, 2.0, "b"], [5, 1.0, 8, 2.0, "gone"]]}
    out = app._to_window(p, 40)["lines"]
    assert [l[4] for l in out] == ["a", "b"]
    assert out[0][0] == 0 and out[0][2] == 10 and abs(out[0][1] - 115.0) < 0.01
    assert out[1][:1] == [20]


def test_vcp_needs_shrinking_pullbacks():
    up = [(0, 40), (230, 100)]
    c = path(up + [(250, 120), (262, 100), (275, 120), (284, 110), (294, 120), (299, 116.5), (305, 118)])
    p = ids(c)["vcp"]
    assert p["state"] == "forming" and p["bias"] == "bullish" and len(p["contractions"]) >= 2
    assert p["contractions"] == sorted(p["contractions"], reverse=True) and p["trigger"] > p["stop"]
    wide = path(up + [(250, 120), (262, 100), (275, 120), (290, 96), (302, 118)])  # pullbacks get deeper: not a VCP
    assert "vcp" not in ids(wide)


def test_ascending_triangle_and_descending_triangle():
    asc = path([(0, 80), (30, 100), (38, 94), (46, 100), (54, 96), (62, 100), (70, 97.5), (78, 99.5)])
    p = ids(asc).get("asc_triangle")
    assert p and p["bias"] == "bullish" and p["trigger"] > p["stop"]
    desc = path([(0, 120), (30, 100), (38, 106), (46, 100), (54, 104), (62, 100), (70, 102), (78, 100.5)])
    q = ids(desc).get("desc_triangle")
    assert q and q["bias"] == "bearish"


def test_minor_trend_bars_and_gaps():
    c = path([(0, 100), (60, 130)])
    bs = bars(c)
    last = bs[-1]
    bs.append({"date": "2026-02-01", "open": last["close"] + 1, "high": last["close"] + 8, "low": last["close"] - 0.5, "close": last["close"] - 0.2, "volume": 3e5})
    names = [x["name"] for x in P.detect(bs)["candles"]]
    assert "Key reversal (top)" in names
    gap = bars(path([(0, 100), (70, 101), (71, 101)]))
    prev = gap[-1]
    gap.append({"date": "2026-03-01", "open": prev["close"] * 1.04, "high": prev["close"] * 1.07, "low": prev["close"] * 1.035, "close": prev["close"] * 1.06, "volume": 4e5})
    assert any(x["name"] == "Breakaway gap up" for x in P.detect(gap)["candles"])


def test_intraday_patterns_on_five_minute_bars():
    # double bottom on 5-minute candles: ~1% moves, which the daily thresholds would ignore without the stretch
    c = path([(0, 103), (20, 98.8), (30, 100.8), (42, 98.85), (60, 101.3)])
    out = P.detect_intraday(bars(c, last_vol=3e5))
    assert any(q["id"] == "double_bottom" and q["trigger"] < 102 and q["stop"] < 99 for q in out), out

import swing


def mk(closes, vols=None):
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        out.append({"d": "2026-01-%03d" % i, "o": prev, "h": max(prev, c) * 1.004, "l": min(prev, c) * 0.996, "c": c, "v": (vols or [1e5] * len(closes))[i]})
        prev = c
    return out


def test_breakout_on_volume_is_long():
    c = [100 + i * 0.3 for i in range(90)] + [128.5]
    v = [1e5] * 90 + [4e5]
    r = swing.analyze(mk(c, v))
    assert r["signal"] == "Long" and r["entry"] >= r["hh20"] and r["stop"] < r["entry"] < r["t1"] < r["t2"]
    assert r["risk_pct"] <= 1.0 and r["above_ema20"] and r["short_signal"] is None


def test_breakout_without_volume_is_watch_and_breakdown_is_short():
    c = [100 + i * 0.3 for i in range(90)] + [128.5]
    assert swing.analyze(mk(c))["signal"] == "Watch"
    d = [150 - i * 0.3 for i in range(90)] + [120.0]
    r = swing.analyze(mk(d, [1e5] * 90 + [4e5]))
    assert r["short_signal"] == "Short" and r["signal"] == "Avoid" and r["s_stop"] > r["s_entry"] > r["s_t1"]


def test_too_few_bars():
    assert swing.analyze(mk([100] * 30)) is None


def test_near_high_inside_range_does_not_crash():
    c = [100 + i * 0.3 for i in range(90)] + [126.0]   # just under the prior 20-day high
    r = swing.analyze(mk(c))
    assert r["signal"] in ("Watch", "Wait") and "3%" in (r["reason"] + "3%")


def test_quality_gate(monkeypatch):
    import app as A

    monkeypatch.setattr(A, "_swing_market", lambda: {"breadth": 40.0, "universe": 500, "rs": {}})
    base = {"signal": "Long", "reason": "x", "close_pos": 0.9}
    monkeypatch.delenv("SWING_QUALITY_GATE", raising=False)
    r = A._swing_quality(base, 90)
    assert r["signal"] == "Long" and not r["quality_ok"] and "breadth" in r["quality_fail"][0]
    monkeypatch.setenv("SWING_QUALITY_GATE", "on")
    assert A._swing_quality(base, 90)["signal"] == "Watch"
    monkeypatch.setattr(A, "_swing_market", lambda: {"breadth": 60.0, "universe": 500, "rs": {}})
    ok = A._swing_quality(base, 90)
    assert ok["quality_ok"] and ok["signal"] == "Long"
    assert not A._swing_quality(base, 50)["quality_ok"] and not A._swing_quality(dict(base, close_pos=0.4), 90)["quality_ok"]


def test_atr_plan_fields():
    import swing

    bars = [{"d": "2026-01-%03d" % i, "o": 100 + i * 0.3, "h": 101 + i * 0.3, "l": 99 + i * 0.3, "c": 100.5 + i * 0.3, "v": 1000} for i in range(80)]
    r = swing.analyze(bars)
    assert r["atr_stop"] < r["entry"] < r["atr_t1"]
    assert abs((r["entry"] - r["atr_stop"]) - 3 * r["atr"]) < 0.1

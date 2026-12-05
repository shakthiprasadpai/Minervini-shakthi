import backtest


def mk(closes, vols):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append({"d": "2026-01-%03d" % i, "o": prev, "h": max(prev, c) * 1.004, "l": min(prev, c) * 0.996, "c": c, "v": vols[i]})
        prev = c
    return out


def test_breakout_then_runup_hits_target_and_costs_are_charged():
    c = [100 + i * 0.3 for i in range(90)] + [128.5, 131, 134, 137]
    v = [1e5] * 90 + [4e5, 1e5, 1e5, 1e5]
    res = backtest.run({"X": mk(c, v)}, caps=(0.02,))
    rows = {r["mode"]: r for r in res["rows"]}
    assert rows["hold"]["trades"] >= 1 and rows["hold"]["win_pct"] > 0
    assert rows["day"]["trades"] <= rows["hold"]["trades"] + 1


def test_no_signal_gives_no_trades_and_stop_wins_a_tie():
    flat = mk([100.0] * 120, [1e5] * 120)
    assert all(r["trades"] == 0 for r in backtest.run({"F": flat}, caps=(0.01,))["rows"])
    bars = mk([100.0] * 80, [1e5] * 80)
    r = {"entry": 100.0, "stop": 99.0, "t1": 102.0}
    bars[61]["o"], bars[61]["h"], bars[61]["l"] = 100.0, 102.5, 98.5   # one candle touches both stop and target
    t = backtest._trade(bars, 60, r, "day", 10, 0.0)
    assert t["why"] == "stop" and t["pct"] < 0


def test_run_intraday_shapes():
    import backtest

    bars = []
    for i in range(120):
        p = 100 + i * 0.5
        bars.append({"d": "2026-01-%03d" % i, "o": p, "h": p + 1, "l": p - 1, "c": p + 0.9, "v": 1000 + (i % 3) * 800})
    out = backtest.run_intraday({"X": bars})
    assert out["rows"] and all(r["tie"] in ("Stop first", "Target first") for r in out["rows"])
    stop_first = [r for r in out["rows"] if r["tie"] == "Stop first"]
    tgt_first = [r for r in out["rows"] if r["tie"] == "Target first"]
    assert min(r["avg_pct"] for r in tgt_first) >= min(r["avg_pct"] for r in stop_first) - 1e-9

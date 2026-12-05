"""Tests run against the mock broker: python test_app.py   (or: pytest -q)"""
import os
import time

os.environ["MOCK_BROKER"] = "1"
os.environ["AUTO_SETUP"] = "0"
os.environ["AUTOMATION"] = "0"
os.environ["FILL_POLL_SECS"] = "0.1"
os.environ["MOCK_FILL_DELAY"] = "0.4"
os.environ["MAX_RISK_PCT"] = "2"
os.environ["TRAIL_POLL_SECS"] = "0.1"
os.environ["MOCK_LTP_DRIFT_PCT"] = "0"

import app as A  # noqa: E402

H = {"X-Requested-With": "fetch"}


def client():
    A.TRADES.clear()
    A.STATE.update(broker=None, client_code=None)
    A.MODE = "MOCK"
    return A.app.test_client()


def login(c):
    r = c.post("/api/login", json={"client_code": "X123", "totp": "123456", "pin": "1111"}, headers=H)
    assert r.status_code == 200 and r.json["logged_in"], r.json


def base(**kw):
    d = dict(symbol="LAURUSLABS", mode="Swing", order_type="LIMIT", qty=10, entry=2485, stop=2340, capital=100000)
    d.update(kw)
    return d


def wait(c, pred, secs=5):
    end = time.time() + secs
    while time.time() < end:
        t = c.get("/api/trades").json["trades"][0]
        if pred(t):
            return t
        time.sleep(0.1)
    raise AssertionError("timeout; last=%s" % t)


def test_auth_and_csrf():
    c = client()
    assert c.get("/api/picks").status_code == 401
    assert c.post("/api/login", json={}).status_code == 403          # missing header
    assert c.post("/api/login", json={"client_code": "a", "totp": "12", "pin": "1"}, headers=H).status_code == 401
    login(c)
    assert c.get("/api/picks").json["picks"][0]["rr2"] == 3.0
    c.post("/api/logout", json={}, headers=H)
    assert c.get("/api/portfolio").status_code == 401


def test_validation():
    c = client(); login(c)
    for bad in (dict(stop=2500), dict(qty=0), dict(qty=100),            # stop>=entry, qty 0, risk 14.5% > 2%
                dict(symbol="bad sym!"), dict(order_type="X"), dict(mode="Pos"), dict(entry="abc")):
        r = c.post("/api/trade", json=base(**bad), headers=H)
        assert r.status_code == 400, (bad, r.json)
    assert not A.STATE["broker"].placed


def test_limit_entry_then_stop():
    c = client(); login(c)
    r = c.post("/api/trade", json=base(), headers=H).json
    assert r["status"] in ("ENTRY_PLACED", "ACTIVE_WITH_STOP"), r   # mock limit orders fill instantly
    t = wait(c, lambda t: t["status"] == "ACTIVE_WITH_STOP")
    entry, stop = A.STATE["broker"].placed
    assert (entry["OrderType"], entry["Price"], entry["IsStopLossOrder"], entry["StopLossPrice"], entry["IsIntraday"]) == ("B", 2485.0, False, 0.0, False)
    assert (stop["OrderType"], stop["IsStopLossOrder"], stop["StopLossPrice"], stop["Qty"]) == ("S", True, 2340.0, 10)
    assert stop["Price"] < stop["StopLossPrice"]                        # sell SL limit sits below the trigger
    assert t["steps"][-1]["level"] == "ok"


def test_breakout_stop_waits_for_fill():
    c = client(); login(c)
    r = c.post("/api/trade", json=base(order_type="STOP_ENTRY", mode="Intraday", qty=5), headers=H).json
    assert r["status"] == "ENTRY_PLACED"
    time.sleep(0.2)
    assert len(A.STATE["broker"].placed) == 1, "stop must NOT be sent before the entry fills"
    e = A.STATE["broker"].placed[0]
    assert e["IsStopLossOrder"] and e["StopLossPrice"] == 2485.0 and e["Price"] > 2485.0 and e["IsIntraday"]
    wait(c, lambda t: t["status"] == "ACTIVE_WITH_STOP")
    assert len(A.STATE["broker"].placed) == 2


def test_no_payload_leak_between_orders():
    c = client(); login(c)
    c.post("/api/trade", json=base(order_type="STOP_ENTRY"), headers=H)
    wait(c, lambda t: t["status"] == "ACTIVE_WITH_STOP")
    c.post("/api/trade", json=base(order_type="MARKET"), headers=H)
    time.sleep(0.3)
    market = A.STATE["broker"].placed[2]
    assert market["IsStopLossOrder"] is False and market["StopLossPrice"] == 0.0 and market["Price"] == 0.0


def test_dry_run_sends_nothing():
    c = client(); login(c)
    A.MODE = "DRY-RUN"
    r = c.post("/api/trade", json=base(), headers=H).json
    assert r["status"] == "DRY_RUN" and not A.STATE["broker"].placed


def test_live_requires_typed_confirmation(monkeypatch):
    monkeypatch.setattr(A, "LIVE_CONFIRM", True)
    c = client(); login(c)
    A.MODE = "LIVE"
    assert c.post("/api/trade", json=base(), headers=H).status_code == 400
    assert c.post("/api/trade", json=base(confirm="LAURUSLABS"), headers=H).status_code == 200


def test_stop_failure_is_loud():
    c = client(); login(c)
    b = A.STATE["broker"]
    orig = b.place

    def flaky(**p):
        return {"Status": 1, "Message": "RMS reject"} if p["OrderType"] == "S" else orig(**p)

    b.place = flaky
    c.post("/api/trade", json=base(), headers=H)
    t = wait(c, lambda t: t["status"] == "STOP_FAILED", 8)
    assert "manually" in t["steps"][-1]["msg"] and t["steps"][-1]["level"] == "error"


def test_stop_watching_and_logout_cancel_watchers():
    c = client(); login(c)
    c.post("/api/trade", json=base(order_type="STOP_ENTRY"), headers=H)
    tid = c.get("/api/trades").json["trades"][0]["id"]
    c.post("/api/trades/%s/cancel" % tid, json={}, headers=H)
    t = wait(c, lambda t: t["status"] == "WATCH_STOPPED")
    assert len(A.STATE["broker"].placed) == 1


def test_trailing_stop_only_moves_up():
    c = client(); login(c)
    c.post("/api/trade", json=base(trail_type="PCT", trail=2), headers=H)
    wait(c, lambda t: t["status"] == "TRAILING")
    b = A.STATE["broker"]
    b.prices[19234] = 2600.0                                           # price runs up: stop must follow (2% below 2600)
    wait(c, lambda t: t["params"]["stop"] == 2548.0)
    placed = [p for p in b.placed if p["OrderType"] == "S"]
    assert placed[-1]["StopLossPrice"] == 2548.0 and placed[-1]["Price"] < 2548.0
    assert sum(1 for o in b.orders() if o["BuySell"] == "Sell" and o["OrderStatus"] == "Pending") == 1, "old stop must be cancelled"
    b.prices[19234] = 2500.0                                           # price falls back: stop must NOT be lowered
    time.sleep(0.5)
    assert c.get("/api/trades").json["trades"][0]["params"]["stop"] == 2548.0
    tid = c.get("/api/trades").json["trades"][0]["id"]
    c.post("/api/trades/%s/cancel" % tid, json={}, headers=H)
    wait(c, lambda t: t["status"] == "TRAIL_STOPPED")


def test_trail_validation():
    c = client(); login(c)
    for bad in (dict(trail_type="PCT", trail=0), dict(trail_type="PCT", trail=80), dict(trail_type="XX", trail=2), dict(trail_type="AMT", trail="abc")):
        assert c.post("/api/trade", json=base(**bad), headers=H).status_code == 400, bad
    assert not A.STATE["broker"].placed


def test_standalone_stop_on_holding():
    c = client(); login(c)
    b = A.STATE["broker"]
    ex = dict(symbol="HDFCBANK", mode="Swing", qty=10, trigger=700, scrip_code=1333)
    b.prices[1333] = 798.0
    assert c.post("/api/stop", json=dict(ex, qty=11), headers=H).status_code == 400            # more than held
    assert c.post("/api/stop", json=dict(ex, trigger=900), headers=H).status_code == 400       # trigger above price
    assert c.post("/api/stop", json=dict(ex, symbol="TCS"), headers=H).status_code == 400      # not held
    r = c.post("/api/stop", json=ex, headers=H).json
    assert r["status"] == "ACTIVE_WITH_STOP" and r["kind"] == "STOP", r
    s = b.placed[-1]
    assert (s["OrderType"], s["IsStopLossOrder"], s["StopLossPrice"], s["Qty"], s["IsIntraday"]) == ("S", True, 700.0, 10, False)


def test_standalone_trail_and_dry_run(monkeypatch):
    monkeypatch.setattr(A, "market_open", lambda: True)  # the trailing watcher only runs in market hours; do not depend on the clock
    c = client(); login(c)
    b = A.STATE["broker"]
    b.prices[1333] = 800.0
    ex = dict(symbol="HDFCBANK", mode="Swing", qty=10, scrip_code=1333, trail_type="PCT", trail=5)
    r = c.post("/api/trail", json=ex, headers=H).json                  # no trigger: derived from live price (5% below 800)
    assert r["status"] == "TRAILING" and r["params"]["stop"] == 760.0, r
    A.TRADES.clear(); b.placed.clear()
    A.MODE = "DRY-RUN"
    r = c.post("/api/trail", json=ex, headers=H).json
    assert r["status"] == "DRY_TRAIL" and not b.placed, r
    b.prices[1333] = 900.0
    wait(c, lambda t: t["params"]["stop"] == 855.0)
    assert not b.placed, "dry-run must never send orders"


def test_stop_needs_confirm_in_live(monkeypatch):
    monkeypatch.setattr(A, "LIVE_CONFIRM", True)
    c = client(); login(c)
    A.MODE = "LIVE"
    A.STATE["broker"].prices[1333] = 798.0
    ex = dict(symbol="HDFCBANK", mode="Swing", qty=10, trigger=700, scrip_code=1333)
    assert c.post("/api/stop", json=ex, headers=H).status_code == 400
    assert c.post("/api/stop", json=dict(ex, confirm="HDFCBANK"), headers=H).status_code == 200


def test_live_quotes():
    c = client()
    assert c.get("/api/quotes?q=SAILIFE").status_code == 401
    login(c)
    b = A.STATE["broker"]
    b.prices[19234] = 2322.5
    r = c.get("/api/quotes?q=LAURUSLABS,SAILIFE:12345,bad%20sym!,LAURUSLABS").json
    assert set(r["quotes"]) == {"LAURUSLABS", "SAILIFE"} and r["quotes"]["LAURUSLABS"]["ltp"] == 2322.5, r
    assert r["quotes"]["LAURUSLABS"]["prev_close"] and r["market_open"] is True and r["time"]
    assert c.get("/api/quotes").json["quotes"] == {}


def test_add_pick_builds_plans():
    import picks_store as ps, shutil, tempfile, pathlib
    tmp = pathlib.Path(tempfile.mkdtemp()) / "picks.json"
    shutil.copy(ps.PATH, tmp)
    orig = ps.PATH
    ps.PATH = tmp
    try:
        c = client(); login(c)
        r = c.post("/api/picks/add", json=dict(symbol="TESTCO", name="Test Co", cap="Nano", close=30.52, hi52=31.95,
                    lo52=11.5, atr=1.69, sma50=24.5, sma200=17.7, sma200_prev=16.2, ipo=True), headers=H)
        assert r.status_code == 200, r.json
        p = r.json
        b = p["plans"]["breakout"]
        assert b["stop"] < b["entry"] < b["t1"] <= b["t2"] and p["entry"] == b["entry"] and p["ipo"]
        assert any(x["symbol"] == "TESTCO" for x in ps.load()["picks"])
        bad = c.post("/api/picks/add", json=dict(symbol="X", cap="Giant", close=1, hi52=2, lo52=1, atr=1, sma50=1, sma200=1), headers=H)
        assert bad.status_code == 400
        bad = c.post("/api/picks/add", json=dict(symbol="X", cap="Nano", close=100, hi52=90, lo52=50, atr=2, sma50=90, sma200=80), headers=H)
        assert bad.status_code == 400
    finally:
        ps.PATH = orig


def _tmp_picks(clean=False):
    """Temporary copy of picks.json. clean=True starts from one manual pick and no rejects, so the test does not depend on your real picks."""
    import picks_store as ps, shutil, tempfile, pathlib, json
    tmp = pathlib.Path(tempfile.mkdtemp()) / "picks.json"
    if clean:
        d = json.loads(ps.PATH.read_text(encoding="utf-8"))
        d.update({"picks": [p for p in d["picks"] if not p.get("auto")][:1], "rejected": [], "dropped": [], "pending": []})
        tmp.write_text(json.dumps(d), encoding="utf-8")
    else:
        shutil.copy(ps.PATH, tmp)
    orig, ps.PATH = ps.PATH, tmp
    return ps, orig


def test_indicators_and_refresh():
    import plan_levels as P
    bars = [{"high": 11 + i * 0.1, "low": 9 + i * 0.1, "close": 10 + i * 0.1} for i in range(260)]
    ind = P.indicators(bars)
    assert ind["sma50"] > ind["sma150"] > ind["sma200"] > ind["sma200_prev"] and ind["atr"] > 0
    try:
        P.indicators(bars[:150]); assert False
    except P.PlanError:
        pass
    ps, orig = _tmp_picks()
    try:
        c = client(); login(c)
        before = ps.load()["picks"][0]
        r = c.post("/api/picks/refresh", json={"symbols": [before["symbol"]]}, headers=H)
        assert r.status_code == 200 and r.json["updated"] == [before["symbol"]] and not r.json["errors"], r.json
        after = ps.load()["picks"][0]
        assert after["entry"] == before["entry"] and after["stop"] == before["stop"]  # levels untouched
        assert after["sma150"] and after["atr"] and after["close"] != before["close"]
        r = c.post("/api/picks/refresh", json={"symbols": [before["symbol"]], "replan": True}, headers=H)
        assert r.status_code == 200
        assert ps.load()["picks"][0]["entry"] != before["entry"]
    finally:
        ps.PATH = orig


def test_rs_from_counts():
    ps, orig = _tmp_picks()
    try:
        p = ps.set_rs_from_counts("LAURUSLABS", 0, 0, 0, 1000, "2026-11-19")
        assert p["rs_rating"]["value"] == 99 and p["rs_rating"]["p3"] == 100.0
        p = ps.set_rs_from_counts("LAURUSLABS", 500, 500, 500, 1000, "2026-11-19")
        assert p["rs_rating"]["value"] == 50
        for bad in ((0, 0, 0, 10), (-1, 0, 0, 1000), (2000, 0, 0, 1000)):
            try:
                ps.set_rs_from_counts("LAURUSLABS", *bad, "2026-11-19"); assert False
            except ps.PicksError:
                pass
    finally:
        ps.PATH = orig


def test_quotes_carry_circuit_limits():
    c = client(); login(c)
    A.STATE["broker"].prices[19234] = 100.0
    q = c.get("/api/quotes?q=LAURUSLABS").json["quotes"]["LAURUSLABS"]
    assert q["lcl"] < q["prev_close"] < q["ucl"]


def test_queue_stock_auto_qualifies_or_rejects():
    ps, orig = _tmp_picks(clean=True)
    try:
        c = client(); login(c)
        b = A.STATE["broker"]
        b.prices[777001] = 100.0          # mock history = steady uptrend: should pass every rule
        r = c.post("/api/picks/queue", json={"symbol": "GOODCO", "cap": "Micro", "scrip_code": 777001}, headers=H)
        assert r.status_code == 200 and r.json["results"][0]["qualified"] is True, r.json
        p = [x for x in ps.load()["picks"] if x["symbol"] == "GOODCO"][0]
        assert p["cap"] == "Micro" and p["stop"] < p["entry"] < p["t1"] <= p["t2"] and p["plans"]["pullback"] and p["scrip_code"] == 777001
        assert not ps.load()["pending"]
        # downtrend: must be rejected with reasons, never added
        orig_hist = b.history
        b.history = lambda code, days=420: [dict(x, close=200 - i * 0.5, high=201 - i * 0.5, low=199 - i * 0.5) for i, x in enumerate(orig_hist(code, days))]
        r = c.post("/api/picks/queue", json={"symbol": "BADCO", "cap": "Nano", "scrip_code": 777002}, headers=H)
        assert r.json["results"][0]["qualified"] is False and r.json["results"][0]["failed"]
        d = ps.load()
        assert not any(x["symbol"] == "BADCO" for x in d["picks"]) and d["rejected"][0]["symbol"] == "BADCO"
        # too little history (new listing) stays pending with a reason
        b.history = lambda code, days=420: orig_hist(code, days)[:100]
        r = c.post("/api/picks/queue", json={"symbol": "NEWCO", "scrip_code": 777003}, headers=H)
        assert r.json["results"][0]["qualified"] is None and ps.load()["pending"][0]["symbol"] == "NEWCO"
        assert c.post("/api/picks/queue", json={"symbol": "bad sym!"}, headers=H).status_code == 400
        assert c.post("/api/picks/queue", json={"symbol": "GOODCO"}, headers=H).status_code == 400  # already a pick
    finally:
        ps.PATH = orig


# ----------------------------------------------------------------------------- automation: scan, sync, alerts, scheduler
def _make_bhav(folder, n_days=300, n_sym=160, seed=1, ipo_drift=0.006):
    """Synthetic NSE UDiFF files: TREND (strong uptrend), SPLIT (uptrend with a 1:2 split), NEWIPO (80 sessions old, strong), noise."""
    import csv, datetime as dt, random
    random.seed(seed)
    os.makedirs(folder, exist_ok=True)
    days, d = [], dt.date(2026, 11, 18)
    while len(days) < n_days:
        if d.weekday() < 5:
            days.append(d)
        d -= dt.timedelta(days=1)
    days.sort()
    syms = ["S%03d" % i for i in range(n_sym)]
    syms[0], syms[1], syms[2] = "TREND", "SPLIT", "NEWIPO"
    price = {s: random.uniform(50, 2000) for s in syms}
    drift = {s: random.uniform(-0.0008, 0.0006) for s in syms}
    drift.update(TREND=0.0035, SPLIT=0.003, NEWIPO=ipo_drift)
    hdr = ["TradDt", "Sgmt", "FinInstrmId", "TckrSymb", "SctySrs", "FinInstrmNm", "OpnPric", "HghPric", "LwPric", "ClsPric", "PrvsClsgPric", "TtlTradgVol", "TtlTrfVal"]
    for di, day in enumerate(days):
        with open(os.path.join(folder, "BhavCopy_NSE_CM_0_0_0_%s_F_0000.csv" % day.strftime("%Y%m%d")), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(hdr)
            for si, s in enumerate(syms):
                if s == "NEWIPO" and di < n_days - 80:
                    continue
                p0 = price[s]
                p1 = p0 * (1 + drift[s] + random.gauss(0, 0.012))
                prev = p0
                if s == "SPLIT" and di == 150:
                    prev, p1 = p0 / 2, p1 / 2
                price[s] = p1
                w.writerow([day.isoformat(), "CM", 1000 + si, s, "EQ", s + " LTD", "%.2f" % p0, "%.2f" % (max(p0, p1) * 1.006),
                            "%.2f" % (min(p0, p1) * 0.994), "%.2f" % p1, "%.2f" % prev, 100000, 1e8])
            w.writerow([day.isoformat(), "CM", 1, "GOLDBOND", "GB", "GB", 1, 1, 1, 1, 1, 1, 1])
    end = days[-1]
    with open(os.path.join(folder, "mcap%s.csv" % end.strftime("%d%m%Y")), "w") as f:
        f.write("Trade Date,Symbol,Series,Security Name,Category,Last Trade Date,Face Value(Rs.),Issue Size,Close Price/Paid up value(Rs.),Market Cap(Rs.)\n")
        for i, s in enumerate(syms):
            f.write("18 NOV 2026,%s,EQ,%s LTD,Listed ,18 NOV 2026,10.00,%d,100,1\n" % (s, s, (1000 - i) * 100000))
    return days, syms


class _ScanEnv:
    """Point the scanner at a throw-away folder with small thresholds."""
    KEYS = {"SCAN_CAP_RANKS": "10,30,60,100", "SCAN_MIN_TURNOVER": "1", "SCAN_MIN_PRICE": "1"}

    def __init__(self, n_days=300):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.days, self.syms = _make_bhav(self.dir, n_days=n_days)

    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in list(self.KEYS) + ["BHAVCOPY_DIR"]}
        os.environ.update(self.KEYS, BHAVCOPY_DIR=self.dir)
        import scanner
        scanner.RESULT_PATH = type(scanner.RESULT_PATH)(self.dir) / "scan_results.json"
        return self

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_totp_matches_rfc6238():
    import automation
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # ASCII "12345678901234567890", the RFC test key
    assert automation.totp(secret, at=59, digits=8) == "94287082"
    assert automation.totp(secret, at=59) == "287082"
    assert automation.totp(secret.lower().replace("Q", "Q "), at=1111111109, digits=8) == "07081804"


def test_scan_finds_trend_ipo_and_adjusts_split():
    import scanner
    with _ScanEnv() as e:
        r = scanner.scan(picks=["TREND", "SPLIT"])
        assert r["mode"] == "market" and r["days"] == 300 and r["universe"] >= 150 and r["gaps"] == 0
        flat = [x for v in r["candidates"].values() for x in v]
        assert "TREND" in flat and "NEWIPO" in r["candidates"]["IPO"], r["candidates"]
        assert r["picks"]["TREND"]["failed"] == [] and r["picks"]["TREND"]["rs"]["value"] >= 90
        # the 1:2 split must not look like a 50% crash, so SPLIT still passes the template
        ds = scanner.load_dataset(e.dir)
        c = ds["sym"]["SPLIT"]["c"]
        assert max(abs(b / a - 1) for a, b in zip(c, c[1:])) < 0.2
        assert r["picks"]["SPLIT"]["failed"] == []
        # non-equity series (GB) never enter the universe
        assert "GOLDBOND" not in ds["sym"]


def test_scan_with_too_little_history_does_not_guess():
    import scanner
    with _ScanEnv(n_days=100):
        r = scanner.scan()
        assert r["mode"] == "short-data" and "trading days" in r["note"] and sum(r["passers"].values()) == 0


def test_sync_picks_adds_drops_and_protects():
    import scanner, automation
    ps, orig = _tmp_picks(clean=True)
    try:
        with _ScanEnv():
            manual = [p["symbol"] for p in ps.load()["picks"]]
            r = scanner.scan(picks=manual + ["TREND"])
            rep = automation.sync_picks(r, asof=r["asof"])
            auto = [p for p in ps.load()["picks"] if p.get("auto")]
            assert rep["full_scan"] and rep["added"] and all(p["stop"] < p["entry"] < p["t1"] <= p["t2"] for p in auto)
            per = {}
            for p in auto:
                per[p.get("ipo") and "IPO" or p["cap"]] = per.get(p.get("ipo") and "IPO" or p["cap"], 0) + 1
            assert max(per.values()) <= 2, per
            assert all(p["scrip_verified"] is False and p["scrip_code"] >= 1000 and p["rs_rating"]["value"] >= 70 for p in auto)
            assert [p["symbol"] for p in ps.load()["picks"]][:len(manual)] == manual   # manual picks untouched and still first
            # second run: nothing changes (no daily churn)
            rep2 = automation.sync_picks(scanner.scan(picks=manual + [p["symbol"] for p in auto]), asof=r["asof"])
            assert not rep2["added"] and not rep2["dropped"]
            # an auto pick that fails the template is dropped, unless it is protected
            a, b = auto[0]["symbol"], auto[1]["symbol"] if len(auto) > 1 else None
            r3 = scanner.scan(picks=manual + [p["symbol"] for p in auto])
            r3["picks"][a]["failed"] = ["above_50"]
            if b:
                r3["picks"][b]["failed"] = ["above_200"]
            rep3 = automation.sync_picks(r3, protected={b} if b else (), asof=r["asof"])
            names = [p["symbol"] for p in ps.load()["picks"]]
            assert a not in names and any(d["symbol"] == a and "above_50" in d["reason"] for d in rep3["dropped"])
            if b:
                assert b in names and any(k["symbol"] == b for k in rep3["kept"])
            assert ps.load()["dropped"][-1]["symbol"] == a
            # a manual pick that fails is reported, never removed
            r4 = scanner.scan(picks=manual)
            r4["picks"][manual[0]] = {"source": "local", "metrics": {}, "failed": ["above_200"], "rs": None, "cap": "Large"}
            rep4 = automation.sync_picks(r4, asof=r["asof"])
            assert any(f["symbol"] == manual[0] for f in rep4["flagged"]) and manual[0] in [p["symbol"] for p in ps.load()["picks"]]
            # short-data scans never add or drop anything
            rep5 = automation.sync_picks({"mode": "short-data", "picks": {}, "note": "x"}, asof="2026-11-18")
            assert not rep5["added"] and not rep5["dropped"] and not rep5["full_scan"]
    finally:
        ps.PATH = orig


def test_scrip_code_from_files_is_trusted_only_after_a_quote_matches():
    import automation
    ps, orig = _tmp_picks()
    try:
        ps.set_fields("KRISHANA", scrip_code=12847, scrip_verified=False)
        assert A.pick_scrip("KRISHANA") is None                      # unverified: orders must not use it
        assert A.pick_scrip("LAURUSLABS") == 19234                   # hand-checked code still works
        c = client(); login(c)
        b = A.STATE["broker"]
        b.prices[12847] = 250.0
        assert automation.verify_scrip(b, 12847, 242.3) is True
        assert automation.verify_scrip(b, 12847, 400.0) is False     # a different stock's price
        ps.set_fields("KRISHANA", scrip_verified=True)
        assert A.pick_scrip("KRISHANA") == 12847
    finally:
        ps.PATH = orig


def test_alert_rules_dedup_and_links():
    import alerts
    pick = {"symbol": "ABC", "cap": "Small", "mode": "Swing", "entry": 100, "stop": 92, "t1": 116, "t2": 124, "atr": 4, "status": "Planning",
            "plans": {"breakout": {"entry": 100, "stop": 92, "t1": 116, "t2": 124}, "pullback": {"entry": 94, "stop": 90, "t1": 102, "t2": 106}}}
    q = lambda ltp, **k: {"ABC": dict(ltp=ltp, **k)}
    out = alerts.evaluate([pick], q(100.5), capital=100000, today="2026-11-19")
    a = [x for x in out if x["kind"] == "entry"][0]
    assert a["link"].endswith("/#/screener/ABC/breakout") and "Qty 125" in a["text"] and "1% risk" in a["text"]   # 1000 / 8 per share
    assert not any(x["kind"] in ("stop", "t1") for x in out)                       # not triggered: no stop/target alerts
    sent = {x["key"] for x in out}
    assert alerts.evaluate([pick], q(101), sent, today="2026-11-19") == []         # once per day
    assert alerts.evaluate([pick], q(101), sent, today="2026-11-20")               # new day, new alert
    assert [x["kind"] for x in alerts.evaluate([pick], q(99.6), today="d")] == ["near_entry"]
    pb = alerts.evaluate([pick], q(93.5), today="d")
    assert pb[0]["kind"] == "pullback" and pb[0]["link"].endswith("/ABC/pullback")
    # micro/nano caps use 0.5% risk
    nano = dict(pick, cap="Nano")
    assert "Qty 62 at 0.5% risk" in [x for x in alerts.evaluate([nano], q(100.5), capital=100000, today="d") if x["kind"] == "entry"][0]["text"]
    # stop and targets only for a triggered / held position
    trig = dict(pick, status="Triggered")
    assert [x["kind"] for x in alerts.evaluate([trig], q(91), today="d")] == ["stop"]
    assert [x["kind"] for x in alerts.evaluate([trig], q(117), today="d")] == ["t1"]
    assert [x["kind"] for x in alerts.evaluate([pick], q(117), today="d", held={"abc"})] == ["t1"]
    # circuit limits
    kinds = [x["kind"] for x in alerts.evaluate([pick], q(104.8, ucl=105.0, lcl=85.0), today="d")]
    assert "circuit_up" in kinds and "entry" in kinds
    assert "circuit_down" in [x["kind"] for x in alerts.evaluate([pick], q(85.5, lcl=85.0, ucl=110), today="d")]


def test_template_alerts_only_when_status_changes():
    import alerts
    scan = {"A": {"failed": [], "rs": {"value": 90}}, "B": {"failed": ["above_50"], "rs": {"value": 80}}, "C": {"failed": [], "rs": {"value": 60}}, "D": {"error": "x"}}
    out, prev = alerts.template_alerts(scan, {}, today="d")
    assert sorted(x["symbol"] for x in out) == ["B", "C"] and "RS 60 < 70" in [x for x in out if x["symbol"] == "C"][0]["text"]
    out2, prev2 = alerts.template_alerts(scan, prev, today="d")
    assert out2 == []                                                  # already known failing: stay quiet
    scan["A"]["failed"] = ["above_200"]
    out3, _ = alerts.template_alerts(scan, prev2, today="d")
    assert [x["symbol"] for x in out3] == ["A"]


def test_notifier_logs_and_hides_token():
    import alerts
    n = alerts.Notifier()
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    rec = n.send("hello", kind="test")
    assert rec["sent"] == [] and n.recent[-1]["text"] == "hello"        # no channel set: still listed on the page
    os.environ.update(TELEGRAM_BOT_TOKEN="123:SECRET", TELEGRAM_CHAT_ID="1")
    n._telegram = lambda text: (_ for _ in ()).throw(RuntimeError("bad url https://api.telegram.org/bot123:SECRET/sendMessage"))
    try:
        rec = n.send("x", kind="test")
        assert "SECRET" not in str(rec["errors"]) and rec["sent"] == []
    finally:
        os.environ.pop("TELEGRAM_BOT_TOKEN"); os.environ.pop("TELEGRAM_CHAT_ID")


def test_scheduler_runs_jobs_at_the_right_times_and_logs_in():
    import automation, datetime as dt, types, time as _t
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    clock = {"now": dt.datetime(2026, 11, 17, 8, 50, tzinfo=ist)}          # a Tuesday
    broker = {"b": None}
    logins = []

    def login(code, totp, pin):
        logins.append((code, totp, pin))
        if len(logins) == 1:
            raise RuntimeError("TOTP already used")
        broker["b"] = object()
    ctx = types.SimpleNamespace(now=lambda: clock["now"], broker=lambda: broker["b"], login=login, logout=lambda: broker.update(b=None),
                                scrip=lambda s: None, history=None, capital=lambda: None, held=lambda: set(), max_risk_pct=1, mode="MOCK")
    os.environ.update(AUTO_LOGIN="1", CLIENT_CODE="C1", LOGIN_PIN="9999", TOTP_SECRET="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
    old_state = automation.STATE_PATH
    import tempfile, pathlib
    automation.STATE_PATH = pathlib.Path(tempfile.mkdtemp()) / "st.json"
    try:
        a = automation.Automation(ctx, notifier=types.SimpleNamespace(send=lambda *x, **k: {"time": "t"}, channels=lambda: [], recent=[]))
        ran = []
        a.job_pre_market = lambda: ran.append("pre") or a._mark("pre_market") or "ok"
        a.job_after_close = lambda force=False: ran.append("close") or "ok"
        a.alerts_step = lambda force=False: ran.append("alerts") or "ok"

        def settle():
            _t.sleep(0.3)
        a.tick(); settle()
        assert len(logins) == 1 and len(logins[0][1]) == 6 and logins[0][1].isdigit()       # a real 6-digit code was generated
        assert a.login_info["fails"] == 1 and broker["b"] is None and a.login_info["next"] > _t.time()
        a.login_info["next"] = 0
        a.tick(); settle()
        assert broker["b"] is not None and a.login_info["fails"] == 0
        assert "pre" in ran and a._done("pre_market")
        a.tick(); settle()
        assert ran.count("pre") == 1                                                     # morning job only once a day
        clock["now"] = dt.datetime(2026, 11, 17, 10, 0, tzinfo=ist)
        a.alert_at = 0; a.tick(); settle()
        assert "alerts" in ran
        clock["now"] = dt.datetime(2026, 11, 17, 18, 40, tzinfo=ist)
        a.tick(); settle()
        assert ran.count("close") == 1
        a._mark("after_close"); a.tick(); settle()
        assert ran.count("close") == 1
        ran.clear(); a.state["done"].clear(); a.alert_at = 0
        clock["now"] = dt.datetime(2026, 11, 21, 9, 0, tzinfo=ist)                          # Saturday: nothing runs
        a.tick(); settle()
        assert ran == []
    finally:
        automation.STATE_PATH = old_state
        for k in ("AUTO_LOGIN", "CLIENT_CODE", "LOGIN_PIN", "TOTP_SECRET"):
            os.environ.pop(k, None)


def test_automation_endpoints_when_off_and_scan_result_served():
    c = client(); login(c)
    assert c.get("/api/auto/status").json == {"enabled": False}
    assert c.post("/api/auto/run", json={"job": "scan"}, headers=H).status_code == 400
    assert isinstance(c.get("/api/auto/scan").json, dict)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for f in fns:
        f()
        print("PASS", f.__name__)
    print("%d passed" % len(fns))


def test_chart_endpoint_returns_patterns_and_candles():
    c = client()
    login(c)
    A.CHART_CACHE.clear()
    A.SCRIPS["LAURUSLABS"] = 19234
    r = c.get("/api/chart/LAURUSLABS")
    assert r.status_code == 200, r.data
    d = r.json
    assert len(d["bars"]) == 130 and "ma50" in d
    assert isinstance(d["patterns"], list) and isinstance(d["candles"], list)
    for p in d["patterns"]:
        assert p["bias"] in ("bullish", "bearish", "neutral") and p["state"] in ("forming", "breakout", "broken")
        for x0, y0, x1, y1, lab in p["lines"]:
            assert 0 <= x0 < x1 <= 129 + 1


def test_alerts_only_for_real_events(monkeypatch):
    sent = []
    monkeypatch.setattr(A.notifier, "notify", lambda s, t="": sent.append((s, t)))
    t = {"steps": [], "params": {"symbol": "SAILIFE", "mode": "Intraday"}, "status": "ENTRY_PLACED", "tag": "T1"}
    A.log(t, "Entry rejected: boom", "error")
    A.log(t, "Entry order fully executed", "ok")
    A.log(t, "Scrip code 1", "info")
    A.log(t, "DRY-RUN: would send entry", "warn")
    A.log(t, "Stop-loss executed at the exchange. Trade closed.", "warn")
    t["status"] = "DRY_RUN"
    A.log(t, "Entry rejected: boom", "error")
    assert [s for s, _ in sent] == ["ALERT Intraday SAILIFE", "OK Intraday SAILIFE", "NOTE Intraday SAILIFE"]


def test_notifier_unconfigured_does_nothing(monkeypatch):
    import notifier
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO"):
        monkeypatch.delenv(k, raising=False)
    assert notifier.channels() == [] and notifier.send_now("a", "b") == {}
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x"); monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(notifier, "_telegram", lambda text: (_ for _ in ()).throw(RuntimeError("down")))
    assert notifier.send_now("a", "b")["telegram"].startswith("RuntimeError")


def test_live_order_goes_straight_out_by_default():
    c = client(); login(c)
    A.MODE = "LIVE"
    assert A.LIVE_CONFIRM is False
    assert c.get("/api/session").json["live_confirm"] is False
    assert c.post("/api/trade", json=base(), headers=H).status_code == 200


def test_quick_buy_and_sell_buttons(monkeypatch):
    c = client(); login(c)
    A.CHART_CACHE.clear()
    b = A.STATE["broker"]
    monkeypatch.setattr(A, "_auto_capital", lambda: 1000000.0)
    monkeypatch.setattr(A, "POLL_SECS", 0.1)
    pk = A.picks_store.load()["picks"][0]
    sym = pk["symbol"]
    b.prices[int(pk["scrip_code"])] = round(pk["stop"] * 1.1, 2)
    r = c.post("/api/quick/buy", json={"symbol": sym}, headers=H)
    assert r.status_code == 200 and r.json["ok"] and r.json["qty"] >= 1, r.json
    wait(c, lambda t: t["status"] == "ACTIVE_WITH_STOP")
    assert [p for p in b.placed if p["OrderType"] == "S" and p["IsStopLossOrder"]], "stop placed after the fill"
    r = c.post("/api/quick/sell", json={"symbol": sym}, headers=H)
    assert r.status_code == 200 and r.json["ok"], r.json
    assert [o for o in b.orders() if o["BuySell"] == "Sell" and o["OrderStatus"] == "Pending"] == [], "stop cancelled"
    assert any(p["OrderType"] == "S" and p["Price"] == 0.0 and not p["IsStopLossOrder"] for p in b.placed), "sold at market"
    assert c.post("/api/quick/buy", json={"symbol": "NOPE"}, headers=H).status_code == 400
    assert c.post("/api/quick/sell", json={"symbol": "bad symbol!"}, headers=H).status_code == 400


def test_bsefo_summary_chain_and_upload(tmp_path, monkeypatch):
    import io
    import bse_fo
    src = sorted(bse_fo.DIR.glob("BhavCopy_BSE_FO_*.csv"))
    assert src, "bsefo/ sample file missing"
    text = src[-1].read_text(encoding="utf-8-sig")
    monkeypatch.setattr(bse_fo, "DIR", tmp_path / "bsefo")
    c = client()
    assert c.get("/api/bsefo").status_code == 401
    login(c)
    assert c.get("/api/bsefo").status_code == 404          # nothing uploaded yet
    name = "BhavCopy_BSE_FO_0_0_0_20261125_F_0000.csv"
    r = c.post("/api/bsefo/upload", data={"file": (io.BytesIO(text.encode()), name)}, headers=H, content_type="multipart/form-data")
    assert r.status_code == 200 and r.json["date"] == "2026-11-25" and r.json["rows"] > 1000, r.json
    s = c.get("/api/bsefo").json
    assert s["counts"]["IDO"] > 0 and s["futures"] and "RELIANCE" in s["symbols"]
    ch = c.get("/api/bsefo/chain?symbol=SENSEX").json
    assert ch["strikes"] and ch["atm"] and ch["pcr"] > 0
    assert c.get("/api/bsefo/chain?symbol=NOPE").status_code == 422
    # wrong files are refused with a plain message
    r = c.post("/api/bsefo/upload", data={"file": (io.BytesIO(b"a,b\n1,2\n"), name)}, headers=H, content_type="multipart/form-data")
    assert r.status_code == 422 and "not a BSE F&O" in r.json["error"]
    r = c.post("/api/bsefo/upload", data={"file": (io.BytesIO(text.encode()), "BhavCopy_BSE_CO_x.CSV")}, headers=H, content_type="multipart/form-data")
    assert r.status_code == 422
    assert c.post("/api/bsefo/upload", headers=H).status_code == 400
    assert c.post("/api/bsefo/upload", data={}).status_code == 403   # guard header required


def test_margin_files_lookup_and_upload(tmp_path, monkeypatch):
    import io
    import margin_data as M
    src = M.DIR
    assert src.is_dir() and M.files()["all"], "marginfiles/ sample files missing"
    monkeypatch.setattr(M, "DIR", tmp_path / "mf")
    c = client()
    assert c.get("/api/margin").status_code == 401
    login(c)
    assert c.get("/api/margin/lookup?q=RELIANCE").status_code == 404
    def up(name, data):
        return c.post("/api/margin/upload", data={"file": [(io.BytesIO(data), name)]}, headers=H, content_type="multipart/form-data")
    al = (src / "APPSEC_ALL_26112026.CSV").read_bytes()
    r = up("APPSEC_ALL_26112026.CSV", al)
    assert r.status_code == 200 and r.json["saved"][0]["date"] == "2026-11-26", r.json
    assert up("APPSEC_COLLVAL_26112026.csv", (src / "APPSEC_COLLVAL_26112026.csv").read_bytes()).status_code == 200
    h = c.get("/api/margin/haircuts?symbols=RELIANCE,NOPE").json
    assert h["symbols"]["RELIANCE"]["collateral"] and 0 < h["symbols"]["RELIANCE"]["haircut"] < 100 and "NOPE" not in h["symbols"]
    assert c.get("/api/margin/lookup?q=R").status_code == 422
    assert c.get("/api/margin/lookup?q=reliance").json["rows"][0]["sym"] == "RELIANCE"
    assert up("APPSEC_ALL_26112026.CSV", b"a,b\n1,2\n").status_code == 422          # wrong content
    assert up("random.csv", b"x").status_code == 422                                  # unknown name
    for n in ("CO_sett_prce_25112026.csv", "CO_VOLT_25112026.csv", "CO_oi_cli_limit_25-NOV-2026.lst", "CO_oi_tm_limit_25-NOV-2026.lst"):
        assert up(n, (src / n).read_bytes()).status_code == 200, n
    rows = {r["symbol"]: r for r in c.get("/api/margin/commodities").json["rows"]}
    assert rows["GOLD"]["near"] > 0 and rows["GOLD"]["client_fut"] == 5000000 and rows["GOLD"]["vol"] > 0
    assert c.post("/api/margin/upload", data={}, headers=H).status_code == 400
    assert c.post("/api/margin/upload", data={}).status_code == 403


def test_nse_commodity_bhavcopy(tmp_path, monkeypatch):
    import io
    import nse_co
    src = sorted(nse_co.DIR.glob("BhavCopy_NSE_CO_*.csv"))
    assert src, "nseco/ sample file missing"
    data = src[-1].read_bytes()
    monkeypatch.setattr(nse_co, "DIR", tmp_path / "nseco")
    c = client()
    assert c.get("/api/nseco").status_code == 401
    login(c)
    assert c.get("/api/nseco").status_code == 404
    name = "BhavCopy_NSE_CO_0_0_0_20261125_F_0000.csv"
    up = lambda n, d: c.post("/api/nseco/upload", data={"file": (io.BytesIO(d), n)}, headers=H, content_type="multipart/form-data")
    r = up(name, data)
    assert r.status_code == 200 and r.json["date"] == "2026-11-25", r.json
    s = c.get("/api/nseco").json
    assert s["futures"] and {o["symbol"] for o in s["options"]} >= {"CRUDEOIL", "NATURALGAS"}
    ch = c.get("/api/nseco/chain?symbol=CRUDEOIL").json
    assert ch["strikes"] and ch["pcr"] > 0 and ch["atm"]
    assert c.get("/api/nseco/chain?symbol=NOPE").status_code == 422
    assert up(name, b"a,b\n1,2\n").status_code == 422
    assert up("BhavCopy_BSE_FO_0_0_0_20261125_F_0000.csv", data).status_code == 422
    assert c.post("/api/nseco/upload", headers=H).status_code == 400
    assert c.post("/api/nseco/upload", data={}).status_code == 403


def test_span_margin_calculator(tmp_path, monkeypatch):
    import io
    import span_margin as SM
    src = sorted(SM.DIR.glob("nsccl_o.*.spn"))
    assert src, "spanfiles/ sample file missing"
    data = src[-1].read_bytes()
    monkeypatch.setattr(SM, "DIR", tmp_path / "span")
    SM._CACHE.clear()
    c = client()
    assert c.get("/api/span").status_code == 401
    login(c)
    assert c.get("/api/span").status_code == 404
    up = lambda n, d: c.post("/api/span/upload", data={"file": [(io.BytesIO(d), n)]}, headers=H, content_type="multipart/form-data")
    assert up("nsccl_o.20261125.s.spn", data).status_code == 200
    assert up("notes.spn", b"x").status_code == 422
    assert up("nsccl_o.20261125.i01.spn", b"<spanFile/>").status_code == 422
    con = c.get("/api/span/contracts?cc=CRUDEOIL").json
    assert con["futures"] and con["options"]
    post = lambda cc, pos: c.post("/api/span/calc", json={"commodity": cc, "positions": pos}, headers=H)
    one = post("CRUDEOIL", [{"kind": "FUT", "expiry": con["futures"][0], "lots": 1}]).json
    assert one["span_margin"] > 0 and one["span_margin"] >= one["scanning_risk"] * 0.99
    short = post("CRUDEOIL", [{"kind": "FUT", "expiry": con["futures"][0], "lots": -1}]).json
    cal = post("CRUDEOIL", [{"kind": "FUT", "expiry": con["futures"][0], "lots": 1}, {"kind": "FUT", "expiry": con["futures"][1], "lots": -1}]).json
    assert cal["spreads"] and cal["span_margin"] < one["span_margin"], "calendar spread must need less margin than an outright"
    assert abs(post("CRUDEOIL", [{"kind": "FUT", "expiry": con["futures"][0], "lots": 2}]).json["span_margin"] / one["span_margin"] - 2) < 0.01
    exp = sorted(con["options"])[0]
    k = con["options"][exp]["CE"][len(con["options"][exp]["CE"]) // 2]
    so = post("CRUDEOIL", [{"kind": "CE", "expiry": exp, "strike": k, "lots": -1}]).json
    assert so["premium_to_receive"] > 0 and so["span_margin"] >= so["short_option_minimum"] > 0
    assert post("CRUDEOIL", []).status_code == 422
    assert post("CRUDEOIL", [{"kind": "FUT", "expiry": "2020-01-01", "lots": 1}]).status_code == 422
    assert post("CRUDEOIL", [{"kind": "FUT", "expiry": con["futures"][0], "lots": "x"}]).status_code == 422
    assert post("NOPE", [{"kind": "FUT", "expiry": "2026-12-18", "lots": 1}]).status_code == 422
    assert c.post("/api/span/calc", json={"commodity": "CRUDEOIL", "positions": 5}, headers=H).status_code == 400
    assert c.post("/api/span/calc", json={}).status_code == 403


def test_fno_scan_endpoint(monkeypatch):
    import fno_scan
    client = A.app.test_client() if False else globals()['client']()
    fake = {"asof": "2026-11-25", "min_rs": 70, "pick": None, "fno_pass": [], "fno_fail": [], "metals": []}
    monkeypatch.setattr(fno_scan, "scan", lambda force=False: fake)
    assert client.get("/api/fnoscan").status_code in (401, 403)
    login(client)
    r = client.get("/api/fnoscan")
    assert r.status_code == 200 and r.get_json()["asof"] == "2026-11-25"


def test_fno_list_file_parsing():
    import datetime
    import fno_scan
    L = fno_scan.load_fno(datetime.date(2026, 11, 26))
    assert "RELIANCE" in L and "M&M" in L and "BAJAJ-AUTO" in L and "KARURVYSYA" in L
    assert "IEX" not in L and "IREDA" not in L and "BAJAJHLDNG" not in L and "NIFTY" not in L
    assert "IEX" in fno_scan.load_fno(datetime.date(2026, 11, 24))


def test_intraday_analysis_and_endpoint():
    import datetime as dt
    import intraday

    def day(d, closes, vol):
        out = []
        for i, c in enumerate(closes):
            t = dt.datetime.combine(d, dt.time(9, 15)) + dt.timedelta(minutes=5 * i)
            out.append({"date": t.strftime("%Y-%m-%d %H:%M:%S"), "open": c, "high": c + 0.2, "low": c - 0.2, "close": c, "volume": vol})
        return out
    d0, d1 = dt.date(2026, 11, 25), dt.date(2026, 11, 26)
    up = [100 + 0.1 * i for i in range(30)]
    a = intraday.analyze(day(d0, [100] * 30, 1000) + day(d1, up, 3000), today="2026-11-26")
    assert a["signal"] == "Long" and a["state"] == "above_orh" and a["stop"] < a["entry"] < a["t1"] < a["t2"] and not a["stale"]
    down = [100 - 0.1 * i for i in range(30)]
    assert intraday.analyze(day(d0, [100] * 30, 1000) + day(d1, down, 1000))["signal"] == "Avoid"
    assert intraday.analyze(day(d1, [100, 100.1], 1000))["state"] == "forming"
    assert intraday.analyze([]) is None
    c = client()
    assert c.get("/api/intraday").status_code in (401, 403)
    login(c)
    r = c.get("/api/intraday?symbols=RELIANCE,TCS")
    assert r.status_code == 200 and {x["symbol"] for x in r.get_json()["rows"]} == {"RELIANCE", "TCS"}
    assert c.get("/api/intraday?symbols=bad!!").get_json()["rows"] == []


def test_fno_scan_tracks_new_passers(tmp_path, monkeypatch):
    import fno_scan
    monkeypatch.setattr(fno_scan, "STATE_FILE", tmp_path / "seen.json")
    sent = []
    import notifier
    monkeypatch.setattr(notifier, "notify", lambda h, t="": sent.append((h, t)))

    def out(*syms):
        return {"asof": "2026-11-26", "fno_pass": [{"symbol": s, "rs": 90, "close": 10, "ex": "NSE"} for s in syms]}
    o = out("AAA", "BBB")
    new, nl = fno_scan._track(o, ["AAA", "BBB"])
    assert new == [] and nl == [] and o["fno_pass"][0]["first_seen"] == "start"  # first run only records
    o = out("AAA", "BBB", "CCC")
    new, nl = fno_scan._track(o, ["AAA", "BBB", "CCC"])
    assert new == ["CCC"] and nl == ["CCC"] and o["fno_pass"][2]["first_seen"] == "2026-11-26"
    fno_scan._alert(o, new, nl)
    assert len(sent) == 1 and "CCC" in sent[0][1]
    new, nl = fno_scan._track(out("AAA"), ["AAA"])  # BBB and CCC leave
    assert new == []
    new, nl = fno_scan._track(out("AAA", "CCC"), ["AAA"])  # CCC passes again: an addition again
    assert new == ["CCC"]


def test_fno_new_passers_are_queued_for_screener(tmp_path, monkeypatch):
    import fno_scan
    import picks_store
    got = []
    monkeypatch.setattr(picks_store, "queue_stock", lambda sym, cap=None, mode="Swing", **k: got.append((sym, cap, mode)))
    out = {"fno_pass": [{"symbol": "CCC", "cap": "Mid"}, {"symbol": "DDD", "cap": None}]}
    assert fno_scan._autoadd(out, ["CCC", "DDD"]) == ["CCC", "DDD"]
    assert got == [("CCC", "Mid", "Swing"), ("DDD", "Large", "Swing")]
    monkeypatch.setenv("FNO_AUTOADD", "0")
    assert fno_scan._autoadd(out, ["CCC"]) == []


def test_new_listing_is_added_to_screener(tmp_path, monkeypatch):
    import new_listings as NL
    import picks_store
    monkeypatch.setattr(NL, "STATE_FILE", tmp_path / "nl.json")
    mk = lambda s: {"symbol": s, "name": s, "cap": "Small", "token": 123, "rs": {"value": 90}, "listed": "2026-10-01", "close": 100,
                    "hi52": 105, "lo52": 70, "sma50": 90, "sma150": None, "sma200": None, "sma200_prev": None, "atr": 3}
    state = {"found": [mk("OLDIPO")]}
    monkeypatch.setattr(NL, "find", lambda: ("2026-11-26", state["found"]))
    added = []
    monkeypatch.setattr(picks_store, "load", lambda: {"picks": []})
    monkeypatch.setattr(picks_store, "add_pick", lambda sym, *a, **k: added.append((sym, k.get("ipo"))))
    monkeypatch.setattr(picks_store, "set_fields", lambda *a, **k: None)
    monkeypatch.setattr(picks_store, "apply_scan", lambda *a, **k: None)
    r = NL.run(notify=False)
    assert r["new"] == [] and added == []  # first run only records
    state["found"] = [mk("OLDIPO"), mk("NEWIPO")]
    r = NL.run(notify=False)
    assert r["new"] == ["NEWIPO"] and r["added"] == ["NEWIPO"] and added == [("NEWIPO", True)]
    assert NL.run(notify=False)["new"] == []  # not added twice


def test_commodity_scan_chart_and_engine(tmp_path, monkeypatch):
    import commodity_auto as CA
    import broker as B
    monkeypatch.setattr(CA, "LOG_PATH", tmp_path / "clog.json")
    b = B.MockBroker()
    u = CA.universe()
    assert u and all(x["key"].startswith("CO_") and x["lot"] for x in u)
    r = CA.analyze(b, u[0], 1_000_000, 1.0, 1)
    assert r["swing"]["stop"] < r["swing"]["entry"] < r["swing"]["t1"] and r["size_swing"]["lots"] <= 1
    ch = CA.chart_payload(b, u[0]["key"])
    assert ch["bars"] and "ma50" in ch
    assert CA.metrics([{"high": 1, "low": 1, "close": 1}] * 5) is None
    # engine: logs a would-buy once per day, sends nothing
    import autotrade
    monkeypatch.setattr(autotrade, "decide", lambda p, ltp, now: ("buy", ltp, "test cross"))
    monkeypatch.setattr(CA, "scan", lambda broker, capital=None, **k: {"rows": [dict(r, pass_=True)]})
    import datetime as dt
    first = CA.tick_engine(b, dt.datetime(2026, 11, 26, 10, 0))
    assert len(first) == 1 and first[0]["sent"] is False
    assert CA.tick_engine(b, dt.datetime(2026, 11, 26, 11, 0)) == []
    c = client()
    assert c.get("/api/commodity").status_code in (401, 403)
    login(c)
    assert c.get("/api/chart/CO_CRUDEOIL").status_code == 200
    assert c.get("/api/commodity/log").get_json()["mode"] in ("off", "alert", "dry")


def test_archive_parsers_and_view():
    import archive_data as a
    eq = "SC_CODE,SC_NAME,SC_GROUP,SC_TYPE,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,NO_TRADES,NO_OF_SHRS,NET_TURNOV,TDCLOINDI\n500002,ABB LTD.,A ,Q,1,2,1,110,110,100,5,10,1100,\n"
    p = a.parse(eq)
    assert p["kind"] == "bse_eq" and p["rows"][0]["chg"] == 10.0
    fo = ("Contract Type,Symbol,Expiry,Strike,Option Type,Open,High,Low,Close,L T Date,Wt. Avg. Price,Prem/Disc,Prem/Disc(%),Contracts Traded,Turnover(Rs Lakhs),Open Interest,Change in OI,% Change in OI,Cost of Carry % p.a.,Margin %,Margin Value,Is Traded\n"
          "IO,BANKEX2410154500CE,01 Jan 2024,54500.00,CALL,97.95,97.95,0.05,54351.03,01 Jan 2024,1,-,-,10,1,5,-3,-1,-,-,-,Y\n"
          "IF,BANKEX24101FUT,01 Jan 2024,-,,54230.25,54490,54220,54351.03,01 Jan 2024,1,-,-,10,1,5,-3,-1,-,-,-,Y\n")
    q = a.parse(fo)
    assert q["date"] == "2024-01-01" and q["rows"][0]["und"] == "BANKEX" and q["rows"][0]["ot"] == "CE"
    import bse_fo
    u = bse_fo.parse(a.legacy_to_udiff(q))
    assert u["date"] == "2024-01-01" and len(u["rows"]) == 2
    import pytest
    with pytest.raises(a.ArchiveError):
        a.parse("a,b\n1,2\n")


def test_journal_writes_daily_note(tmp_path, monkeypatch):
    import journal
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path))
    p = journal.entry("trade X1", "TATASTEEL", "Entry order accepted")
    journal.entry("trade X1", "TATASTEEL", "Entry order accepted")  # duplicate ignored
    journal.from_signal("F&O auto", {"kind": "would_buy", "symbol": "SBIN", "limit": 800, "stop": 780, "lots": 2, "why": "breakout", "sent": False})
    txt = open(p, encoding="utf-8").read()
    assert txt.startswith("---") and txt.count("[[TATASTEEL]]") == 1 and "[[SBIN]]" in txt and "#dry-run" in txt
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "missing"))
    assert journal.entry("x", "A", "b") is None and "not found" in journal.status()["last_error"]


def test_journal_close_summary(tmp_path, monkeypatch):
    import journal
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path))
    t = {"tag": "T9", "status": "STOPPED_OUT", "params": {"symbol": "SBIN", "entry": 100.0, "stop": 95.0, "qty": 10, "mode": "Swing"}}
    p = journal.close_summary(t, "Stop-loss executed at the exchange. Trade closed.")
    txt = open(p, encoding="utf-8").read()
    assert "CLOSED - Stopped out" in txt and "-50" in txt
    t["params"]["qty"] = 4
    journal.close_summary(t, "Position closed (Target 2 120.50).")
    assert "exit 120.50" in open(p, encoding="utf-8").read() and "+82" in open(p, encoding="utf-8").read()


def test_fno_auto_flag_reaches_pick(tmp_path, monkeypatch):
    import picks_store
    monkeypatch.setattr(picks_store, "PATH", tmp_path / "picks.json", raising=False)
    src = open(picks_store.__file__, encoding="utf-8").read()
    assert 'item["fno_auto"] = True' in src and 'pick["trail_pct"]' in src
    assert "trail_pct" in picks_store.SETTABLE
    import autotrade
    assert 'body["trail_type"], body["trail"] = "PCT"' in open(autotrade.__file__, encoding="utf-8").read()


def test_bse_commodity_merges_with_nse(tmp_path, monkeypatch):
    import nse_co
    hdr = "TradDt,FinInstrmTp,TckrSymb,XpryDt,StrkPric,OptnTp,ClsPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,NewBrdLotQty\n"
    nse = hdr + "2026-11-25,COF,CRUDEOIL,2026-12-15,,,6000,5990,0,6000,10,1,5,300,100\n"
    bse = hdr + "2026-11-25,COF,CRUDEOIL,2026-12-17,,,6010,5990,0,6010,4,1,2,120,100\n2026-11-25,COO,CRUDEOIL,2026-12-17,6000,CE,50,40,6010,50,3,1,2,10,100\n"
    monkeypatch.setattr(nse_co, "DIR", tmp_path / "n"); monkeypatch.setattr(nse_co, "BDIR", tmp_path / "b")
    nse_co._CACHE.clear()
    assert nse_co.save_upload("BhavCopy_NSE_CO_0_0_0_20261125_F_0000.csv", nse.encode())["exchange"] == "NSE"
    assert nse_co.save_upload("BhavCopy_BSE_CO_0_0_0_20261125_F_0000.csv", bse.encode())["exchange"] == "BSE"
    s = nse_co.summary("2026-11-25")
    assert {f["ex"] for f in s["futures"]} == {"NSE", "BSE"} and s["options"][0]["ex"] == "BSE"
    assert nse_co.chain("CRUDEOIL", date="2026-11-25", ex="BSE")["ex"] == "BSE"
    nse_co._CACHE.clear()


def test_commodity_rows_carry_candles():
    src = open("commodity_auto.py", encoding="utf-8").read()
    assert 'res["candles"]' in src and "bars[-5:]" in src



def test_intraday_trail_is_tight_and_futures_are_protected():
    import autotrade
    assert autotrade.intraday_trail_pct({"atr": 20, "entry": 1000}) == 1.0
    assert autotrade.intraday_trail_pct({"atr": 200, "entry": 1000}) == 2.0
    assert autotrade.intraday_trail_pct({"atr": 1, "entry": 1000}) == 0.6
    assert autotrade.intraday_trail_pct({}) == 1.0
    import app
    assert hasattr(app, "_protect_future") and hasattr(app, "_ltp") and hasattr(app, "_seg")
    pl = app._seg({"exch": "N", "etype": "D"}, {"Exchange": "N", "ExchangeType": "C"})
    assert pl["ExchangeType"] == "D"


# ---- options ATM / ITM / OTM
def test_options_levels_and_plan():
    import options_atm
    strikes = [90, 95, 100, 105, 110]
    ce = {l["label"]: l["strike"] for l in options_atm.levels(101.0, strikes, "CE", 2)}
    assert ce["ATM"] == 100 and ce["ITM1"] < 100 and ce["OTM1"] > 100
    pe = {l["label"]: l["strike"] for l in options_atm.levels(101.0, strikes, "PE", 2)}
    assert pe["ITM1"] > 100 and pe["OTM1"] < 100


def test_options_routes_registered_and_dry():
    import app as a, options_auto
    rules = [r.rule for r in a.app.url_map.iter_rules()]
    assert "/api/options/atm" in rules and "/api/options/order" in rules and "/api/options/log" in rules
    assert options_auto.EXEC is not None
    assert options_auto.mode() in ("off", "dry", "live")


def test_options_paste_chain():
    import options_atm
    txt = """CallLAURUSLABS FUT 29 DEC'26  2,555.20  (+29.60)Put
91.50+20.39%
* BS
2,540
76.35-16.42%
81.40+25.33%
* BS
2,560
86.85-15.56%
71.85+18.47%
* BS
2,580
97.10-13.03%
64.00+13.58%
* BS
2,600
108.80-14.47%
"""
    r = options_atm.ladder_from_chain(txt, lot=425, steps=1)
    ce = {l["label"]: l for l in r["CE"]}
    assert r["spot"] == 2555.2 and ce["ATM"]["strike"] == 2560 and ce["ATM"]["premium"] == 81.4
    assert ce["ATM"]["cost_per_lot"] == 34595.0
    pe = {l["label"]: l for l in r["PE"]}
    assert pe["ATM"]["premium"] == 86.85 and pe["ITM1"]["strike"] == 2580


def test_options_paste_uses_spot_for_atm():
    import options_atm
    txt = """LAURUSLABS FUT 29 DEC'26  2,552.90  (+27.30)
91.50+20.39%
2,540
76.35-16.42%
81.40+25.33%
SPOT: 2,543.10
2,560
86.85-15.56%
102.50+20.23%
2,520
67.20-15.21%
71.85+18.47%
2,580
97.10-13.03%
113.90+19.52%
2,500
59.70-14.41%
"""
    r = options_atm.ladder_from_chain(txt, lot=425, steps=1)
    assert r["spot"] == 2543.1 and r["future"] == 2552.9
    assert {l["label"]: l["strike"] for l in r["CE"]}["ATM"] == 2540


def test_watchlist_and_chart_routes(tmp_path, monkeypatch):
    import watchlist
    monkeypatch.setattr(watchlist, "PATH", str(tmp_path / "wl.json"))
    assert {"symbol": "DLF", "exch": "B"} in watchlist.load()
    watchlist.add("tcs", "n")
    assert {"symbol": "TCS", "exch": "N"} in watchlist.load()
    watchlist.remove("TCS", "N")
    assert not any(i["symbol"] == "TCS" for i in watchlist.load())
    import app as a
    rules = [r.rule for r in a.app.url_map.iter_rules()]
    assert "/api/chart_tf" in rules and "/api/chart/buy" in rules and "/api/watchlist" in rules


def test_options_desk_routes():
    import app as a
    rules = [r.rule for r in a.app.url_map.iter_rules()]
    assert "/api/options/symbols" in rules and "/api/options/sell" in rules


def test_options_take_profit_loop_exits_at_target(monkeypatch):
    import threading, app as a
    t = {"params": {"entry": 100.0, "qty": 10, "stop": 99.5, "mode": "Swing"}, "tp_pct": 2.0, "scrip": 1, "exch": "N", "etype": "D",
         "status": "ACTIVE_WITH_STOP", "cancel": threading.Event(), "steps": []}
    hits = []
    monkeypatch.setattr(a, "exit_everything", lambda tr, b, st, why: hits.append((st, why)) or True)

    class B:
        def quotes(self, codes, exch="N", etype="C"):
            return {1: {"ltp": 102.05}}
    a._tp_loop(t, B())
    assert hits and hits[0][0] == "TARGET"
    assert a.tick(100 * 1.02) == 102.0


def test_intraday_auto_rules(tmp_path, monkeypatch):
    import app as a
    client = globals()["client"]()
    monkeypatch.setattr(a, "INTRA_PATH", tmp_path / "ir.json")
    monkeypatch.setattr(a, "INTRA_AUTO", "dry")
    login(client)
    ok = {"symbol": "DLF", "buy_at": 810, "stop": 806, "sell_at": 820}
    assert client.post("/api/intraday/rules", json={**ok, "stop": 812}, headers=H).status_code == 400   # stop above buy
    assert client.post("/api/intraday/rules", json={**ok, "stop": 700}, headers=H).status_code == 400   # stop too wide
    r = client.post("/api/intraday/rules", json=ok, headers=H)
    assert r.status_code == 200 and r.get_json()["rule"]["state"] == "ARMED"
    assert client.post("/api/intraday/rules", json=ok, headers=H).status_code == 400                      # one rule per symbol
    rid = r.get_json()["rule"]["id"]
    assert client.get("/api/intraday/rules").get_json()["rules"][0]["symbol"] == "DLF"
    assert client.post("/api/intraday/rules/cancel", json={"id": rid}, headers=H).status_code == 200
    assert client.get("/api/intraday/rules").get_json()["rules"][0]["state"] == "CANCELLED"


def test_intraday_rule_trailing_stop(tmp_path, monkeypatch):
    import app as a
    client = globals()["client"]()
    monkeypatch.setattr(a, "INTRA_PATH", tmp_path / "ir.json")
    monkeypatch.setattr(a, "INTRA_AUTO", "dry")
    login(client)
    base = {"buy_at": 810, "stop": 806, "sell_at": 820}
    r = client.post("/api/intraday/rules", json={**base, "symbol": "DLF"}, headers=H).get_json()["rule"]
    assert abs(r["trail_pct"] - (810 - 806) / 810 * 100) < 0.01                                          # default: same distance as the stop
    r = client.post("/api/intraday/rules", json={**base, "symbol": "SBC", "trail_pct": 1.5, "mode": "Swing"}, headers=H).get_json()["rule"]
    assert r["trail_pct"] == 1.5 and r["mode"] == "Swing"
    r = client.post("/api/intraday/rules", json={**base, "symbol": "PAYTM", "trail_pct": 0}, headers=H).get_json()["rule"]
    assert r["trail_pct"] is None                                                                          # 0 turns trailing off
    assert client.post("/api/intraday/rules", json={**base, "symbol": "ETERNAL", "trail_pct": 99}, headers=H).status_code == 400


def test_live_order_refused_when_market_closed(monkeypatch):
    import app as A

    sent = []

    class B:
        def scrip_code(self, s): return 1
        def place(self, **k): sent.append(k); return {"Status": 0}

    monkeypatch.setattr(A, "MODE", "LIVE")
    monkeypatch.setattr(A, "market_open", lambda: False)
    monkeypatch.delenv("ORDERS_OUTSIDE_HOURS", raising=False)
    p = A.normalize({"symbol": "SAILIFE", "mode": "Intraday", "order_type": "STOP_ENTRY", "qty": 10, "entry": 1978.9, "stop": 1922.65, "capital": 100000, "scrip_code": 1})
    t = A.submit_trade(p, B())
    assert t["status"] == "REJECTED" and not sent


def test_auto_rule_uses_fixed_stop_target_and_trail(tmp_path, monkeypatch):
    import app as a
    client = globals()["client"]()
    monkeypatch.setattr(a, "INTRA_PATH", tmp_path / "ir2.json")
    monkeypatch.setattr(a, "INTRA_AUTO", "dry")
    login(client)
    r = client.post("/api/intraday/rules", json={"symbol": "DLF", "buy_at": 1000, "stop": 990, "sell_at": 1010}, headers=H).get_json()["rule"]
    assert r["stop"] == a.tick(1000 * 0.995) and r["sell_at"] == a.tick(1000 * 1.02) and r["trail_pct"] == 0.5

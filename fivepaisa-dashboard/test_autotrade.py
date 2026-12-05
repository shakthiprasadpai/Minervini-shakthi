import datetime as dt
import time
import types

import pytest

from test_app import H, base, client, login  # sets the test environment before app is imported
import app as A  # noqa: E402
import autotrade  # noqa: E402

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


# ------------------------------------------------------------------ the entry rules
P_BREAK = {"symbol": "X", "entry": 100.0, "stop": 95.0, "order_type": "STOP_ENTRY"}
P_PULL = {"symbol": "X", "entry": 100.0, "stop": 95.0, "order_type": "LIMIT"}


def test_breakout_rules():
    assert autotrade.decide(P_BREAK, 99.5, None)[0] == "wait"          # not yet through the trigger
    act, px, _ = autotrade.decide(P_BREAK, 100.4, None)
    assert act == "buy" and 100.4 <= px <= 101.0
    assert autotrade.decide(P_BREAK, 101.5, None)[0] == "wait"         # more than 1% above: no chasing
    assert autotrade.decide(P_BREAK, 94.0, None)[0] == "wait"          # at or below the stop


def test_pullback_rules():
    assert autotrade.decide(P_PULL, 103, None)[0] == "wait"
    assert autotrade.decide(P_PULL, 100.1, None) == ("buy", 100.0, "price 100.10 reached the pullback entry 100.00")
    assert autotrade.decide(P_PULL, 94, None)[0] == "wait"


def test_wide_stop_is_refused_and_size_respects_caps():
    assert autotrade.decide({**P_BREAK, "stop": 90}, 100.5, None)[0] == "wait"     # 10% stop
    assert autotrade.size(100000, 1, 100, 95, 0) == 200                            # Rs1000 risk / Rs5
    assert autotrade.size(100000, 1, 100, 95, 10000) == 100                        # order value cap


# ------------------------------------------------------------------ the trader loop with a fake clock
class Ctx:
    def __init__(self, picks, ltp, now, held=()):
        self.p, self.ltp, self._now, self._held, self.sent, self.alerts = picks, ltp, now, held, [], []
        self.broker_ = types.SimpleNamespace(quotes=lambda codes: {c: {"ltp": self.ltp} for c in codes})
        self.trade_list = []
        self.max_risk_pct, self.max_order_value = 1.0, 200000

    def now(self): return self._now
    def broker(self): return self.broker_
    def capital(self): return 100000.0
    def held(self): return self._held
    def picks(self): return self.p
    def trades(self): return self.trade_list
    def notify(self, s, t=""): self.alerts.append(s)
    def submit(self, body, extra):
        self.sent.append((body, extra))
        return {"status": "ENTRY_PLACED"}


def trader(ctx, monkeypatch, tmp_path, m="live"):
    monkeypatch.setenv("AUTOTRADE", m)
    monkeypatch.setattr(autotrade, "STATE_PATH", tmp_path / "s.json")
    return autotrade.AutoTrader(ctx)


MON_10AM = dt.datetime(2026, 11, 23, 10, 0, tzinfo=IST)
PICK = {"symbol": "ABC", "entry": 100.0, "stop": 95.0, "t1": 110.0, "t2": 120.0, "order_type": "STOP_ENTRY", "scrip_code": 5, "auto_trade": True, "mode": "Swing"}


def test_buys_once_with_exit_levels(monkeypatch, tmp_path):
    c = Ctx([PICK], 100.5, MON_10AM)
    t = trader(c, monkeypatch, tmp_path)
    assert t.tick_once() == ["ABC"] and t.tick_once() == []             # second pass: already bought today
    body, extra = c.sent[0]
    assert body["order_type"] == "LIMIT" and body["qty"] == 172 and body["stop"] == 95.0   # sized from the 100.80 limit, Rs5.80 risk a share
    assert extra["auto"] and extra["exit"] == {"t1": 110.0, "t2": 120.0, "square": False}


def test_only_switched_on_picks_and_not_held(monkeypatch, tmp_path):
    off = dict(PICK, auto_trade=False)
    assert trader(Ctx([off], 100.5, MON_10AM), monkeypatch, tmp_path).tick_once() == []
    assert trader(Ctx([PICK], 100.5, MON_10AM, held={"ABC"}), monkeypatch, tmp_path).tick_once() == []


def test_dry_mode_sends_nothing_but_alerts(monkeypatch, tmp_path):
    c = Ctx([PICK], 100.5, MON_10AM)
    t = trader(c, monkeypatch, tmp_path, "dry")
    assert t.tick_once() == ["ABC"] and c.sent == [] and c.alerts and t.status()["entries"][0]["result"].startswith("dry run")


def test_outside_hours_and_weekend(monkeypatch, tmp_path):
    for when in (dt.datetime(2026, 11, 23, 9, 10, tzinfo=IST), dt.datetime(2026, 11, 23, 15, 0, tzinfo=IST), dt.datetime(2026, 11, 21, 10, 0, tzinfo=IST)):
        assert trader(Ctx([PICK], 100.5, when), monkeypatch, tmp_path).tick_once() == []


def test_max_trades_per_day(monkeypatch, tmp_path):
    picks = [dict(PICK, symbol=s, scrip_code=i) for i, s in enumerate("ABCDE", 1)]
    c = Ctx(picks, 100.5, MON_10AM)
    t = trader(c, monkeypatch, tmp_path)
    assert len(t.tick_once()) == 3 and t.tick_once() == []


def test_daily_loss_limit_stops_new_entries(monkeypatch, tmp_path):
    c = Ctx([PICK], 100.5, MON_10AM)
    t = trader(c, monkeypatch, tmp_path)
    t.state["entries"] = [{"symbol": "OLD"}]
    c.trade_list = [{"auto": True, "status": "STOPPED_OUT", "params": {"symbol": "OLD", "entry": 100, "stop": 90, "qty": 250}}]   # Rs2500 loss > 2% of 100000
    assert t.tick_once() == [] and "AUTO-TRADE HALTED" in c.alerts


# ------------------------------------------------------------------ exits on the mock broker
def start_auto_trade(c, monkeypatch, t1, t2, mode="Swing", qty=10):
    monkeypatch.setattr(A, "POLL_SECS", 0.1)
    monkeypatch.setattr(A, "EXIT_POLL_SECS", 0.1)
    p = A.normalize(base(order_type="LIMIT", mode=mode, qty=qty, capital=1000000))
    tr = A.submit_trade(p, A.STATE["broker"], {"auto": True, "exit": {"t1": t1, "t2": t2, "square": mode == "Intraday"}})
    return tr


def until(pred, secs=6):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_target1_sells_half_and_moves_stop_to_cost(monkeypatch):
    c = client(); login(c)
    b = A.STATE["broker"]
    tr = start_auto_trade(c, monkeypatch, 2600, 2900)
    assert until(lambda: tr["status"] == "ACTIVE_WITH_STOP")
    b.prices[19234] = 2610.0
    assert until(lambda: tr["xit"].get("t1_done") and tr["params"]["qty"] == 5)
    sells = [p for p in b.placed if p["OrderType"] == "S"]
    assert any(s["Qty"] == 5 and s["Price"] == 0.0 and not s["IsStopLossOrder"] for s in sells), "half sold at market"
    assert until(lambda: tr["params"]["stop"] == 2485.0 and tr["status"] == "ACTIVE_WITH_STOP")   # stop now at cost
    assert sum(1 for o in b.orders() if o["BuySell"] == "Sell" and o["OrderStatus"] == "Pending") == 1
    tr["cancel"].set()


def test_target2_closes_everything(monkeypatch):
    c = client(); login(c)
    b = A.STATE["broker"]
    tr = start_auto_trade(c, monkeypatch, 2600, 2900)
    assert until(lambda: tr["status"] == "ACTIVE_WITH_STOP")
    b.prices[19234] = 2950.0
    assert until(lambda: tr["status"] == "EXITED_T2")
    assert [o for o in b.orders() if o["BuySell"] == "Sell" and o["OrderStatus"] == "Pending"] == [], "no stop left behind"
    assert any(p["OrderType"] == "S" and p["Qty"] == 10 and p["Price"] == 0.0 for p in b.placed)


def test_intraday_square_off(monkeypatch):
    c = client(); login(c)
    b = A.STATE["broker"]
    A.MODE = "LIVE"                                                    # square-off only applies on a real clock
    monkeypatch.setattr(A, "market_open", lambda: True)
    monkeypatch.setattr(A, "now_ist", lambda: dt.datetime(2026, 11, 23, 15, 16, tzinfo=IST))
    tr = start_auto_trade(c, monkeypatch, 2600, 2900, mode="Intraday")
    assert until(lambda: tr["status"] == "SQUARED_OFF")
    assert [o for o in b.orders() if o["BuySell"] == "Sell" and o["OrderStatus"] == "Pending"] == []
    assert any(p["OrderType"] == "S" and p["Qty"] == 10 and p["Price"] == 0.0 for p in b.placed)

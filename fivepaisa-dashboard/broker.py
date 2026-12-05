"""Broker adapters.

RealBroker  - wraps the official py5paisa SDK.
MockBroker  - in-memory fake (no network, no credentials) for trying the UI and for tests.

Both expose the same small interface used by app.py:
    login(client_code, totp, pin)  funds()  holdings()  positions()  orders()
    place(**payload)  cancel(exch_order_id)  scrip_code(symbol)  ltp(scrip_code)  quotes(codes)
"""
import itertools
import os
import socket
import threading
import time


def _force_ipv4():
    """5paisa accepts orders only from IP addresses you registered with them, and registers IPv4. On a home or mobile
    connection Windows often reaches 5paisa over IPv6 instead, which is never on that list ("Your IP [2409:...] is not
    authorized"). So resolve every host to IPv4 only. Set FORCE_IPV4=0 to turn this off."""
    if os.getenv("FORCE_IPV4", "1").strip().lower() in ("0", "no", "false", "off"):
        return
    real = socket.getaddrinfo

    def v4_first(host, port, family=0, *a, **k):
        res = real(host, port, family, *a, **k)
        return [r for r in res if r[0] == socket.AF_INET] or res

    socket.getaddrinfo = v4_first
    # urllib3 (used by requests, and so by the 5paisa SDK) picks the address family itself; pin it to IPv4 as well.
    try:
        import urllib3.util.connection as _uc

        _uc.allowed_gai_family = lambda: socket.AF_INET
    except Exception:
        pass
    # The 5paisa SDK sends orders with httpx, which has its own connect path: bind it to IPv4 too.
    try:
        import httpx

        _orig = httpx.HTTPTransport.__init__

        def _v4_transport(self, *a, **k):
            if k.get("local_address") is None:
                k["local_address"] = "0.0.0.0"
            _orig(self, *a, **k)

        httpx.HTTPTransport.__init__ = _v4_transport
    except Exception:
        pass
    print("IPv4 only: ON (orders will go out from your IPv4 address). Set FORCE_IPV4=0 in .env to turn off.")


_force_ipv4()


class BrokerError(Exception):
    pass


def _why(res):
    """Pull a human message out of whatever the 5paisa SDK returned (never contains secrets)."""
    try:
        if isinstance(res, dict):
            for k in ("Message", "message", "Status", "error"):
                if res.get(k):
                    return str(res[k])[:200]
            body = res.get("body") or res.get("Body")
            if isinstance(body, dict):
                for k in ("Message", "message"):
                    if body.get(k):
                        return str(body[k])[:200]
            head = res.get("head") or res.get("Head")
            if isinstance(head, dict) and head.get("statusDescription"):
                return str(head["statusDescription"])[:200]
        elif res:
            return str(res)[:200]
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------- real
class RealBroker:
    name = "5paisa"

    CRED_KEYS = ("APP_SOURCE", "APP_NAME", "USER_ID", "PASSWORD", "USER_KEY", "ENCRYPTION_KEY")

    def __init__(self):
        from py5paisa import FivePaisaClient  # imported lazily so mock mode needs no SDK

        missing = [k for k in self.CRED_KEYS if not os.getenv(k)]
        if missing:
            raise BrokerError("Missing in .env: " + ", ".join(missing))
        self.client = FivePaisaClient(cred={k: os.environ[k] for k in self.CRED_KEYS})
        self.client_code = None
        self._scrips = None
        # The SDK mutates one shared request payload, so every SDK call is serialised.
        self._lock = threading.RLock()

    def login(self, client_code, totp, pin):
        with self._lock:
            import io, contextlib

            buf = io.StringIO()
            res = None
            msgs = []
            sink = None
            try:  # the SDK reports the real reason through loguru, not its return value
                from loguru import logger

                sink = logger.add(lambda m: msgs.append(str(m).strip()), level="INFO", format="{message}")
            except Exception:
                logger = None
            try:
                with contextlib.redirect_stdout(buf):
                    res = self.client.get_totp_session(client_code, totp, pin)
            finally:
                if sink is not None:
                    logger.remove(sink)
            sdk_msgs = [m for m in msgs if not m.startswith("RequestToken:")]
            if sdk_msgs:
                buf.write(" | ".join(sdk_msgs))
            if not getattr(self.client, "access_token", ""):
                why = _why(res) or buf.getvalue().strip()[:200]
                print("5paisa login failed. SDK said: %r | printed: %r" % (res, buf.getvalue().strip()[:300]))
                raise BrokerError(
                    "5paisa login failed"
                    + (" (5paisa says: %s)" % why if why else "")
                    + ". Check client code, a fresh 6-digit TOTP from your authenticator app, your PIN and the API keys in .env."
                )
            self.client_code = client_code

    def oauth_url(self, response_url):
        from urllib.parse import quote

        return "https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index?VendorKey=%s&ResponseURL=%s" % (
            quote(os.environ["USER_KEY"]), quote(response_url, safe=""))

    def login_token(self, request_token):
        """Login with the one-time RequestToken that 5paisa's own login page returns (no TOTP step in this app)."""
        with self._lock:
            import contextlib, io

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    self.client.get_oauth_session(request_token)
                except Exception as e:  # SDK errors are not always clean
                    raise BrokerError("5paisa token login failed: %s" % e)
            if not getattr(self.client, "access_token", ""):
                raise BrokerError("5paisa did not accept that request token. Tokens expire in minutes and work once: log in again to get a new one.")
            self.client_code = getattr(self.client, "client_code", None) or os.getenv("CLIENT_CODE") or "5paisa"

    def funds(self):
        with self._lock:
            return self.client.margin() or []

    def holdings(self):
        with self._lock:
            return self.client.holdings() or []

    def positions(self):
        with self._lock:
            return self.client.positions() or []

    def orders(self):
        with self._lock:
            return self.client.order_book() or []

    def place(self, **payload):
        """The SDK swallows errors, prints them and returns None. Capture that text so the trade log says why."""
        import contextlib, io

        buf = io.StringIO()
        with self._lock:
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    res = self.client.place_order(**payload)
            except Exception as e:
                print("5paisa place_order raised: %r" % (e,))
                return {"Status": -1, "Message": "5paisa call failed: %s: %s" % (type(e).__name__, e)}
        said = buf.getvalue().strip()
        if said:
            print("5paisa place_order SDK output: %s" % said[:500])
        if res is None:
            return {"Status": -1, "Message": "5paisa returned nothing" + (" (SDK said: %s)" % said[:300] if said else "")
                    + ". Usual causes: the login session expired (log in again), the IP is not whitelisted yet, or 5paisa is down."}
        return res

    def cancel(self, exch_order_id):
        with self._lock:
            return self.client.cancel_order(exch_order_id=str(exch_order_id))

    def quotes(self, codes, exch="N", etype="C"):
        """{scrip_code: {"ltp": float, "prev_close": float|None}} for NSE cash scrips, in one feed call."""
        codes = [int(c) for c in codes]
        if not codes:
            return {}
        with self._lock:
            res = self.client.fetch_market_feed_scrip([{"Exch": exch, "ExchType": etype, "ScripCode": c} for c in codes])
        rows = res.get("Data") if isinstance(res, dict) else None
        self.last_feed = {"rows": len(rows or []), "keys": sorted(rows[0].keys())[:30] if rows and isinstance(rows[0], dict) else [],
                          "message": str((res or {}).get("Message") or (res or {}).get("Status") or "")[:120] if isinstance(res, dict) else str(res)[:120]}
        out = {}

        def num(r, keys):
            for k in keys:
                try:
                    if r.get(k):
                        return float(r[k])
                except (TypeError, ValueError):
                    pass
            return None

        for r in rows or []:
            try:
                code = int(r.get("Token") or r.get("ScripCode") or (codes[0] if len(codes) == 1 else 0))
            except (TypeError, ValueError):
                continue
            ltp = num(r, ("LastRate", "LTP", "Ltp", "LastTradedPrice"))
            if code and ltp:
                out[code] = {"ltp": ltp, "prev_close": num(r, ("PClose", "PrevClose", "PreviousClose")),
                             "volume": num(r, ("Volume", "TotalQty", "TotalVolume", "Vol", "TotalTradedQty")),
                             "lcl": num(r, ("LowerCircuitLimit", "LowerCktLimit", "LowerCircuit", "LCL")),
                             "ucl": num(r, ("UpperCircuitLimit", "UpperCktLimit", "UpperCircuit", "UCL"))}
        return out

    def history(self, scrip_code, days=420, exch="N", etype="C"):
        """Daily candles for an NSE cash scrip (other exchange/segment through exch/etype), oldest first: [{"date","open","high","low","close","volume"}]."""
        import datetime as dt

        to = dt.date.today()
        frm = to - dt.timedelta(days=int(days))
        with self._lock:
            res = self.client.historical_data(exch, etype, int(scrip_code), "1d", frm.isoformat(), to.isoformat())
        rows = []
        if hasattr(res, "to_dict"):  # pandas DataFrame
            rows = res.to_dict("records")
        elif isinstance(res, dict):
            d = res.get("data") or res.get("Data") or {}
            rows = d.get("candles") if isinstance(d, dict) else d
        out = []
        for r in rows or []:
            try:
                if isinstance(r, dict):
                    low = {str(k).lower(): v for k, v in r.items()}
                    t, o, h, l, c, v = (low.get(k) for k in ("datetime", "open", "high", "low", "close", "volume"))
                else:
                    t, o, h, l, c, v = (list(r) + [None] * 6)[:6]
                out.append({"date": str(t)[:10], "open": float(o), "high": float(h), "low": float(l), "close": float(c),
                            "volume": float(v or 0)})
            except (TypeError, ValueError):
                continue
        out.sort(key=lambda b: b["date"])
        return out

    def intraday(self, scrip_code, interval="5m", days=6, exch="N", etype="C"):
        """Intraday candles for an NSE cash scrip, oldest first: date is "YYYY-MM-DD HH:MM:SS"."""
        import datetime as dt

        to = dt.date.today()
        frm = to - dt.timedelta(days=int(days))
        with self._lock:
            res = self.client.historical_data(exch, etype, int(scrip_code), interval, frm.isoformat(), to.isoformat())
        rows = []
        if hasattr(res, "to_dict"):
            rows = res.to_dict("records")
        elif isinstance(res, dict):
            d = res.get("data") or res.get("Data") or {}
            rows = d.get("candles") if isinstance(d, dict) else d
        out = []
        for r in rows or []:
            try:
                if isinstance(r, dict):
                    low = {str(k).lower(): v for k, v in r.items()}
                    t, o, h, l, c, v = (low.get(k) for k in ("datetime", "open", "high", "low", "close", "volume"))
                else:
                    t, o, h, l, c, v = (list(r) + [None] * 6)[:6]
                out.append({"date": str(t)[:19].replace("T", " "), "open": float(o), "high": float(h),
                            "low": float(l), "close": float(c), "volume": float(v or 0)})
            except (TypeError, ValueError):
                continue
        out.sort(key=lambda b: b["date"])
        return out

    def ltp(self, scrip_code):
        """Last traded price for an NSE cash scrip, or None if the feed returned nothing."""
        q = self.quotes([scrip_code]).get(int(scrip_code))
        return q["ltp"] if q else None

    def fut_scrip(self, exch, etype, symbol, expiry):
        """Scrip code of a futures contract from the scrip master. expiry is YYYY-MM-DD. Returns None if not found."""
        with self._lock:
            if self._scrips is None:
                self._scrips = self.client.get_scrips()
            df = self._scrips
        return find_future(df, exch, etype, symbol, expiry)

    def option_contracts(self, exch, symbol):
        """Option contracts of one stock on NSE ('N') or BSE ('B') from the scrip master."""
        import options_atm
        with self._lock:
            if self._scrips is None:
                self._scrips = self.client.get_scrips()
            df = self._scrips
        return options_atm.parse_contracts(df, exch, symbol)

    def cash_scrip(self, exch, symbol):
        """Cash-segment scrip code on NSE (N) or BSE (B). BSE is matched on the scrip-master Name, which may not equal the NSE symbol."""
        if exch != "B":
            return self.scrip_code(symbol)
        with self._lock:
            if self._scrips is None:
                self._scrips = self.client.get_scrips()
            df = self._scrips
        cols = {c.lower(): c for c in df.columns}
        m = df[(df[cols["exch"]] == "B") & (df[cols["exchtype"]] == "C") & (df[cols["name"]].astype(str).str.upper() == symbol.upper())]
        if m.empty:
            raise LookupError("%s was not found on BSE cash in the scrip master" % symbol)
        return int(m.iloc[0][cols["scripcode"]])

    def spot(self, exch, symbol):
        """Live cash price of the underlying: on its own exchange when that scrip is found, else the NSE price."""
        code, ex = None, exch
        if exch == "B":
            with self._lock:
                if self._scrips is None:
                    self._scrips = self.client.get_scrips()
                df = self._scrips
            cols = {c.lower(): c for c in df.columns}
            try:
                m = df[(df[cols["exch"]] == "B") & (df[cols["exchtype"]] == "C") & (df[cols["name"]].astype(str).str.upper() == symbol.upper())]
                if not m.empty:
                    code = int(m.iloc[0][cols["scripcode"]])
            except KeyError:
                pass
        if code is None:
            code, ex = self.scrip_code(symbol), "N"
        q = self.quotes([code], exch=ex, etype="C").get(int(code))
        if not q or not q.get("ltp"):
            raise LookupError("No live price for %s" % symbol)
        return float(q["ltp"])

    def scrip_code(self, symbol):
        with self._lock:
            if self._scrips is None:
                self._scrips = self.client.get_scrips()
            df = self._scrips
        cols = {c.lower(): c for c in df.columns}
        try:
            exch, etype, code, name, series = (cols[k] for k in ("exch", "exchtype", "scripcode", "name", "series"))
        except KeyError:
            raise BrokerError("Unexpected scrip-master columns: %s" % list(df.columns))
        m = df[(df[exch] == "N") & (df[etype] == "C") & (df[series] == "EQ") & (df[name].str.upper() == symbol.upper())]
        if m.empty:
            raise LookupError("No NSE EQ scrip code found for %s. Enter the scrip code manually." % symbol)
        return int(m.iloc[0][code])


def find_future(df, exch, etype, symbol, expiry):
    """Pick one futures contract out of a scrip-master table by exchange, segment, root name and expiry date."""
    import datetime as dt
    cols = {c.lower(): c for c in df.columns}
    need = ("exch", "exchtype", "scripcode", "name")
    if any(k not in cols for k in need):
        return None
    d = dt.date.fromisoformat(expiry)
    forms = {d.strftime("%d %b %Y").upper(), d.strftime("%d%b%Y").upper(), d.isoformat(), d.strftime("%d-%b-%Y").upper(),
             d.strftime("%d %b %y").upper()}
    sym = symbol.upper()
    m = df[(df[cols["exch"]] == exch) & (df[cols["exchtype"]] == etype)]
    names = m[cols["name"]].astype(str).str.upper()
    root = m[cols["symbolroot"]].astype(str).str.upper() if "symbolroot" in cols else None
    hit = m[names.str.startswith(sym + " ") & names.map(lambda n: any(f in n for f in forms))]
    if root is not None:
        hit = hit[(~hit[cols["name"]].astype(str).str.upper().str.contains(" CE | PE ", regex=True))]
    hit = hit[~hit[cols["name"]].astype(str).str.upper().str.contains(r"\b(?:CE|PE)\b", regex=True)]
    if hit.empty:
        return None
    return int(hit.iloc[0][cols["scripcode"]])


# --------------------------------------------------------------------------- mock
class MockBroker:
    """Fake broker. Limit/market buys fill at once, breakout (trigger) buys fill after
    MOCK_FILL_DELAY seconds, stop-loss sells stay pending like a real resting stop."""

    name = "MOCK"
    CODES = {"LAURUSLABS": 19234, "SAILIFE": 12345}

    def __init__(self):
        self.client_code = None
        self._orders = []
        self._ids = itertools.count(1000)
        self._lock = threading.RLock()
        self.placed = []  # every payload received, for tests
        self.fill_delay = float(os.getenv("MOCK_FILL_DELAY", "4"))
        self.prices = {}  # scrip code -> last price; tests can set it directly
        self.drift = float(os.getenv("MOCK_LTP_DRIFT_PCT", "0.4"))  # each price check moves the mock price up by this %

    def login(self, client_code, totp, pin):
        if not (client_code and str(totp).isdigit() and len(str(totp)) == 6 and pin):
            raise BrokerError("Mock login: enter any client code, a 6-digit TOTP and a PIN.")
        self.client_code = client_code

    def oauth_url(self, response_url):
        return response_url + "?RequestToken=MOCK"

    def login_token(self, request_token):
        if not request_token:
            raise BrokerError("Mock login: paste any request token.")
        self.client_code = "MOCK"

    def funds(self):
        return [{"AvailableMargin": 250000.0, "Ledgerbalance": 250000.0, "NetAvailableMargin": 250000.0}]

    def holdings(self):
        return [{"Symbol": "HDFCBANK", "Quantity": 10, "AvgRate": 780.5, "CurrentPrice": 798.15, "Exch": "N"}]

    def positions(self):
        return []

    def orders(self):
        with self._lock:
            now = time.time()
            for o in self._orders:
                if o["OrderStatus"] == "Pending" and o.get("_fill_at") and now >= o["_fill_at"]:
                    o["OrderStatus"] = "Fully Executed"
                    o["TradedQty"] = o["Qty"]
            return [{k: v for k, v in o.items() if not k.startswith("_")} for o in self._orders]

    def place(self, **p):
        with self._lock:
            self.placed.append(dict(p))
            oid = next(self._ids)
            is_trigger = bool(p.get("IsStopLossOrder"))
            buy = p["OrderType"] == "B"
            o = {
                "BrokerOrderId": oid,
                "ExchOrderID": str(5000000 + oid),
                "RemoteOrderID": p.get("RemoteOrderID", ""),
                "ScripCode": p["ScripCode"],
                "BuySell": "Buy" if buy else "Sell",
                "Qty": p["Qty"],
                "TradedQty": 0,
                "Rate": p["Price"],
                "TriggerRate": p.get("StopLossPrice", 0),
                "OrderStatus": "Pending",
                "_fill_at": None,
            }
            if not is_trigger:
                o["OrderStatus"], o["TradedQty"] = "Fully Executed", p["Qty"]
            elif buy:
                o["_fill_at"] = time.time() + self.fill_delay
            self._orders.append(o)
            return {"Status": 0, "Message": "Success", "BrokerOrderID": oid, "ExchOrderID": "0",
                    "RemoteOrderID": p.get("RemoteOrderID", "")}

    def cancel(self, exch_order_id):
        with self._lock:
            for o in self._orders:
                if str(o["ExchOrderID"]) == str(exch_order_id) and o["OrderStatus"] == "Pending":
                    o["OrderStatus"] = "Cancelled"
                    return {"Status": 0, "Message": "Success"}
            return {"Status": 1, "Message": "Order not found or not pending"}

    def intraday(self, scrip_code, interval="5m", days=6, exch="N", etype="C"):
        """Synthetic, deterministic 5-minute sessions so the Intraday page works in MOCK mode."""
        import datetime as dt

        base = float(self.prices.get(int(scrip_code), 100.0))
        out, day, made = [], dt.date.today(), 0
        sessions = []
        while len(sessions) < 5:
            if day.weekday() < 5:
                sessions.append(day)
            day -= dt.timedelta(days=1)
        for si, d in enumerate(reversed(sessions)):
            for i in range(75):
                t = dt.datetime.combine(d, dt.time(9, 15)) + dt.timedelta(minutes=5 * i)
                c = base * (0.97 + 0.006 * si + 0.0004 * i) * (1 + 0.001 * ((i * 7) % 5 - 2))
                out.append({"date": t.strftime("%Y-%m-%d %H:%M:%S"), "open": c, "high": c * 1.001,
                            "low": c * 0.999, "close": c, "volume": 1e4 * (1 + (i % 4) * (1 if si == 4 else 0.5))})
        return out

    def ltp(self, scrip_code):
        with self._lock:
            sc = int(scrip_code)
            if sc not in self.prices:
                last = [p for p in self.placed if p["ScripCode"] == sc]
                self.prices[sc] = float((last[-1].get("StopLossPrice") or last[-1]["Price"]) if last else 100.0)
            self.prices[sc] = round(self.prices[sc] * (1 + self.drift / 100), 2)
            return self.prices[sc]

    def quotes(self, codes, exch="N", etype="C"):
        out = {}
        for c in codes:
            p = self.ltp(c)
            pc = round(p / 1.01, 2)
            out[int(c)] = {"ltp": p, "prev_close": pc, "lcl": round(pc * 0.95, 2), "ucl": round(pc * 1.05, 2)}
        return out

    def history(self, scrip_code, days=420, exch="N", etype="C"):
        """Synthetic, deterministic uptrend so refresh works in MOCK mode."""
        import datetime as dt

        base = float(self.prices.get(int(scrip_code), 100.0))
        n = 260
        out = []
        for i in range(n):
            c = base * (0.6 + 0.4 * i / (n - 1)) * (1 + 0.01 * ((i * 7) % 5 - 2) / 2)
            d = dt.date.today() - dt.timedelta(days=n - 1 - i)
            out.append({"date": d.isoformat(), "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1e5})
        return out

    def fut_scrip(self, exch, etype, symbol, expiry):
        return 200000 + abs(hash((symbol, expiry))) % 90000

    def option_contracts(self, exch, symbol):
        import datetime as dt
        base = float(self.prices.get(self.scrip_code(symbol), 100.0))
        step = 5.0 if base < 500 else 10.0 if base < 1500 else 50.0
        c0 = round(base / step) * step
        exp = (dt.date.today() + dt.timedelta(days=10)).isoformat()
        return [{"expiry": exp, "cp": cp, "strike": c0 + k * step, "scrip": 300000 + abs(hash((symbol, cp, k))) % 90000, "lot": 100}
                for cp in ("CE", "PE") for k in range(-6, 7)]

    def spot(self, exch, symbol):
        return float(self.prices.get(self.scrip_code(symbol), 100.0))

    def cash_scrip(self, exch, symbol):
        return self.scrip_code(symbol)

    def scrip_code(self, symbol):
        return self.CODES.get(symbol.upper(), 100000 + abs(hash(symbol)) % 90000)


def make_broker():
    return MockBroker() if os.getenv("MOCK_BROKER") == "1" else RealBroker()

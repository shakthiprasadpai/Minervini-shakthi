"""Your trading watchlist (symbol + exchange N/B), kept in watchlist.json. Seeded from the MTFW list."""
import json, os, re, threading

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")
SEED = [{"symbol": "DLF", "exch": "N"}, {"symbol": "DLF", "exch": "B"}, {"symbol": "INDIGO", "exch": "N"},
        {"symbol": "LAURUSLABS", "exch": "N"}, {"symbol": "SAILIFE", "exch": "N"}, {"symbol": "TVSMOTOR", "exch": "N"}]
_L = threading.Lock()


def load():
    with _L:
        try:
            with open(PATH, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                return d
        except (OSError, ValueError):
            pass
        return [dict(x) for x in SEED]


def _save(items):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=1)
    os.replace(tmp, PATH)


def add(symbol, exch="N"):
    symbol, exch = str(symbol).strip().upper(), str(exch or "N").upper()
    if exch not in ("N", "B") or not re.fullmatch(r"[A-Z0-9&\-]{1,20}", symbol):
        raise ValueError("Symbol or exchange is not valid")
    items = load()
    if not any(i["symbol"] == symbol and i["exch"] == exch for i in items):
        items.append({"symbol": symbol, "exch": exch})
        with _L:
            _save(items)
    return items


def remove(symbol, exch="N"):
    items = [i for i in load() if not (i["symbol"] == str(symbol).upper() and i["exch"] == str(exch).upper())]
    with _L:
        _save(items)
    return items

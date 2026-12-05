"""Quick self-test for the MCP server. Does not touch picks.json (works on a temp copy)."""
import asyncio, shutil, tempfile, pathlib
import picks_store as ps

tmp = pathlib.Path(tempfile.mkdtemp()) / "picks.json"
shutil.copy(ps.PATH, tmp)
ps.PATH = tmp  # all reads/writes below hit the copy

import mcp_server as m

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("PASS  " if cond else "FAIL  ") + name)

tools = [t.name for t in asyncio.run(m.mcp.list_tools())]
check("5 tools registered", tools == ["dashboard_status", "list_picks", "update_market_data", "set_plan", "size_position"])
picks = m.list_picks()["picks"]
check("list_picks returns picks", len(picks) >= 2)
sym = picks[0]["symbol"]
r = m.set_plan(sym, "pullback", 100, 95, 110, 115)
check("set_plan accepts good levels", r.get("plans", {}).get("pullback", {}).get("entry") == 100)
check("set_plan rejects stop above entry", "error" in m.set_plan(sym, "pullback", 100, 105, 110, 115))
check("update_market_data works", m.update_market_data(sym, "2026-11-13", close=99).get("close") == 99)
check("size_position", m.size_position(500000, 1, 2495, 2340)["qty"] == 32)
print("dashboard_status:", m.dashboard_status())
print("\nALL PASSED" if ok else "\nSOME FAILED")

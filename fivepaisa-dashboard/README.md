# 5paisa Trade Desk

Login, screener, order ticket with automatic stop-loss, portfolio, orders, logout. Runs only on your computer (127.0.0.1).

## Run

```
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                  # fill in your 5paisa API keys
python app.py                                         # open http://127.0.0.1:5000
```

Login is one button, **Log in with 5paisa (OTP)**: you enter your OTP on 5paisa's own page and land back in the dashboard signed in. If you come back without being signed in, open the "Paste the RequestToken" box and paste the address. (The redirect address must be allowed in your 5paisa developer app.)

## Modes (badge at the top right)

| Mode | How | What happens |
|---|---|---|
| MOCK | `MOCK_BROKER=1` | Fake broker, no credentials. Try the whole flow. |
| DRY-RUN | default | Real 5paisa login and portfolio. **No orders are sent.** |
| LIVE | `LIVE_TRADING=yes` | Real orders. You must type the symbol to confirm each one. |

Go in this order: MOCK, then DRY-RUN, then LIVE with **quantity 1** on a cheap stock, then real size.

## How a trade executes

1. Pick a stock, set entry, stop, capital and risk %. Quantity is sized so a stop-out loses the risk % you chose.
2. The ENTRY order is sent (breakout trigger, limit or market).
3. A watcher thread checks the order book. **Only after the entry is fully executed** does it send the STOP-LOSS sell (SL-limit: trigger = your stop, limit = trigger minus `SL_LIMIT_BUFFER_PCT`).
4. If the stop cannot be placed after 3 tries the trade shows STOP FAILED in red: place a stop in 5paisa yourself.
5. If a breakout entry has not filled after `FILL_WATCH_TIMEOUT_SECS` (default 4 h) it is cancelled.

Keep the app running until a breakout entry has filled. If you close it, a pending entry has no stop attached.
Logging out stops the watchers; orders already at 5paisa are not touched.

## Buy, Stop-loss and Trailing stop buttons

- **Buy** (Screener ticket): entry order, then the stop-loss once it fills (as above). Set **Trailing stop** to *Trail by %* or *Trail by Rs* and the stop then follows the highest price up after the fill. It never moves down.
- **Stop-loss** and **Trail** (Portfolio page, on each holding or open position): place a SELL SL-limit for shares you already hold, or start trailing it. The server refuses a quantity larger than what you hold, and a trigger at or above the current price.
- Moving a stop = cancel the old SL order, then place the new one. If the new one cannot be placed the trade shows STOP FAILED in red: place a stop in 5paisa yourself.
- Trailing runs in this app (checks every `TRAIL_POLL_SECS`, default 15; moves only when the stop rises by `TRAIL_MIN_STEP_PCT`, default 0.25%) during market hours only. Keep the app running. Intraday trailing stops at 15:20.
- DRY-RUN: trailing is simulated with the real price and logs "would raise stop"; nothing is sent. LIVE needs the typed symbol, as for buys.
- First live use: the price feed call (`fetch_market_feed_scrip` in `broker.py ltp()`) and cancel-then-place could not be tested against a real account. Try quantity 1 first.

## Guard rails (`.env`)

`MAX_RISK_PCT` (default 2) and `MAX_ORDER_VALUE` (default 200000) are enforced by the server, not just the page. Long trades only; stop must be below entry.

## Verify on first live use

Written against the `py5paisa` SDK source, but order-book field names and the exact response shapes could not be tested against a real account here. On your first 1-share trade check that: the scrip code resolves (otherwise type it in the ticket), the order book shows the entry as executed (the status text is matched on "executed"), and the stop appears as a pending sell. Adjust `classify()` and `find_order()` in `app.py` if your order book uses different wording.

## Files

`app.py` server and trade logic · `broker.py` real and mock broker · `static/index.html` the UI · `picks.json` screener list (edit it, or generate it from your screen) · `test_app.py` tests (`python test_app.py`).

Not investment advice. Trading can lose more than you expect; gaps can fill your stop below the stop price.

## MCP server (Claude integration)

`mcp_server.py` lets Claude read and update the picks, size positions and check whether the dashboard is running. It shares `picks.json` with the dashboard, so changes show up on the Screener page. It has **no order tools**: orders are placed only from the dashboard.

```
pip install -r requirements-mcp.txt
claude mcp add fivepaisa-desk -- python C:\path\to\mcp_server.py     # Claude Code
```

For Claude Desktop, merge `mcp_config.json` into `claude_desktop_config.json` (fix the path), then restart the app.
Tools: `dashboard_status`, `list_picks`, `update_market_data`, `set_plan`, `size_position`.


## Automation (scan, alerts, auto-login)

The Automation page in the dashboard shows what is running. Nothing here places an order: alerts carry a link that opens the
Screener with the order ticket filled in, and you press Confirm yourself.

**Daily timetable (IST, Mon-Fri)**

| Time | Job |
|---|---|
| 08:45 | Morning check: download any missing bhavcopy days, re-check every pick against the 7 trend-template rules, refresh numbers and RS, add or drop auto picks, send the summary |
| 09:15-15:30 | Alerts every 45 s: near entry, entry, pullback entry, stop, T1, T2, circuit limits |
| 18:30 on | Evening scan: download the day's bhavcopy (retries every 20 min until 22:30), scan the whole market, update the shortlist, send the summary |

**One-time setup**
1. Copy the lines from `automation.env.example` into `.env` and fill in what you want (Telegram and/or email for alerts; the auto-login values if you want it).
2. Optional: set `BHAVCOPY_DIR` to a folder that already has NSE bhavcopy files. Missing days are downloaded into it. The first download of about 290 days takes several minutes.
3. Double-click `install_tasks.bat` to start the server by itself at 08:30 on weekdays and at logon. `uninstall_tasks.bat` removes them.

**How the scan chooses stocks**
- Data sources, in order: bhavcopy files in the folder, then automatic download from NSE, then 5paisa candles (for your picks, and for `watchlist.csv` symbols when the folder holds under about 210 trading days).
- A stock must pass all 7 trend-template rules, have a local RS rating of at least 70, a price of at least Rs 10 and an average daily turnover of at least Rs 50 lakh.
- Cap bucket comes from market-cap rank: Large 1-100, Mid 101-250, Small 251-500, Micro 501-1000, Nano 1001+ (`SCAN_CAP_RANKS`). Recent listings under 200 sessions go to the IPO bucket with a relaxed template.
- Two per bucket. An auto-added pick that still qualifies keeps its slot, so the list does not change every day.
- Auto-added picks are tagged and can be dropped when they stop qualifying, unless you hold them or they are Triggered. Your own picks are never removed; if one fails the template you get an alert.
- Prices are adjusted for splits and bonuses using the exchange's previous-close column.
- RS rating = 40% 3-month + 30% 6-month + 30% 12-month return percentile among liquid NSE stocks (a listing under 6 months old uses its 3-month return only).
- A scrip code that comes from a bhavcopy file is only used for an order after a live 5paisa quote for it is within 10% of that stock's close. Until then the ticket asks you to enter the code.


## "Access denied. Your IP ... is not authorized"

5paisa only accepts orders from IP addresses registered in your API settings. The dashboard now sends all broker traffic over IPv4 (`FORCE_IPV4=1`, the default; set `0` to turn it off). Open `http://127.0.0.1:5000/api/myip` to see the public IPv4 address your orders leave from, and register that address with 5paisa. If your provider changes the address, the registration stops matching and you need to update it.

## Alerts to Telegram and e-mail

The dashboard can message you when a real order is accepted or filled, when a stop-loss is placed or hit, and on every error
(for example "entry filled but stop could not be placed"). Dry runs send nothing. Both channels are optional.

1. Telegram: in Telegram open @BotFather, send `/newbot`, copy the token into `TELEGRAM_BOT_TOKEN`. Send your new bot any message,
   open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the number after `"chat":{"id":` into `TELEGRAM_CHAT_ID`.
2. E-mail: fill `SMTP_USER`, `SMTP_PASSWORD`, `EMAIL_TO` in `.env`. For Gmail turn on 2-step verification and create an App Password
   (Google Account > Security > App passwords); use that as `SMTP_PASSWORD`.
3. Run `python notifier.py` in the dashboard folder: it sends a test and prints ok or the error. Then restart the dashboard.

Set `NOTIFY=off` to silence everything. Keep the bot token and the app password only in `.env`, never in `.env.example`.

## Automatic entry and exit

Tick the **Auto** box on a pick in the Desk table to let the dashboard buy it by itself. Nothing is bought for a pick you have not ticked.

`AUTOTRADE` in `.env` is the master switch: `off`, `dry` (the default: decides, logs and alerts, sends no orders) or `live`
(real orders; they still need `LIVE_TRADING=yes`). Run `dry` for a few sessions before you set `live`.

Entry rules, checked every 20 s on weekdays from 09:20 to 14:45 (Intraday picks until 14:30):
- Breakout picks: buy when the price is at or above the entry and no more than 1% above it (no chasing). Pullback picks: buy when the price is at or just under the entry and still above the stop.
- A LIMIT order is sent a little above the price (max 1% over the entry). The stop-loss is placed automatically after the fill, as for a manual order.
- Stop no more than 8% below the entry. Quantity from `MAX_RISK_PCT` of available margin, capped by `MAX_ORDER_VALUE`.
- Once per symbol per day, skipping anything you already hold. At most `AUTOTRADE_MAX_TRADES` (3) entries a day.
- No new entries once the day's losses reach `AUTOTRADE_MAX_DAILY_LOSS_PCT` (2) of capital. A stopped-out trade counts as the loss at its stop.

Exits for an auto trade: the stop-loss (and trailing, if set) as before; at **target 1** half is sold at market and the stop on the rest moves to cost;
at **target 2** the rest is sold and the stop cancelled; **Intraday** trades are squared off at 15:15 (stop cancelled, sold at market).

Not checked: breakout volume (not known early in the day) and the Nifty filter. Market orders for exits can slip on thin stocks. Learning tool, not advice.

## BSE F&O bhavcopy
The **BSE F&O** page reads `BhavCopy_BSE_FO_0_0_0_YYYYMMDD_F_0000.csv` files from the `bsefo/` folder. Upload the day's file with the Upload button (or copy it into `bsefo/`). The page shows the SENSEX / BANKEX / other index option chain (PCR, max pain), index and stock futures, and the Screener gets a "BSE F&O" column (futures OI, PCR, call wall) for stocks that trade on BSE F&O. `BhavCopy_BSE_CO_...` files are not used.

## Margin and MCX files
The **Margin & MCX** page reads the exchange files in `marginfiles/` (APPSEC_ALL, APPSEC_COLLVAL, MF_VAR, CO_sett_prce, CO_VOLT, CO_oi_cli_limit, CO_oi_tm_limit). Upload several at once; each file is recognised by its name and checked before saving. It gives a haircut lookup for shares, bonds and mutual funds, and a table of MCX futures with settlement price, carry, volatility and open-interest limits. The Screener also shows each pick's haircut.

## NSE commodity bhavcopy
The **NSE Commodity** page reads `BhavCopy_NSE_CO_0_0_0_YYYYMMDD_F_0000.csv` from `nseco/` (upload it on the page). It shows commodity futures, an option chain with PCR and max pain for each commodity, and turnover. The smaller NSE commodity files (CO_NSE_FO/OP, fut, futexp, of, oo, opt, optexp, co) are parts of this file and are not used. The SPAN risk file is not used.

## SPAN margin (NSE commodity)
The **SPAN Margin** page reads the exchange's SPAN risk files (`nsccl_o.YYYYMMDD.i01` to `i09`, and `.s` for final) from `spanfiles/` and estimates margin for a commodity position: scanning risk over the 16 scenarios, calendar spread charge, and the short option minimum. The newest file by its own timestamp is used; upload new ones on the page. It does not include exposure margin, extreme-loss margin, premium on bought options (shown separately) or broker add-ons, so treat it as a floor, not your broker's final figure.

## F&O + metals Minervini scan
Page "F&O Scan" (`GET /api/fnoscan`, `?refresh=1` to rescan). Runs the trend template and RS rating on the F&O and metal stock lists in `fno_scan.py` using the local bhavcopy, and shows the top pick with breakout and pullback levels. Read only: it places no orders.

## Intraday scan
Page "Intraday" (`GET /api/intraday`, optional `?symbols=A,B`). Reads 5-minute candles from 5paisa for the top F&O scan leaders plus your picks and shows VWAP, the 15-minute opening range, relative volume, a Long/Watch/Wait/Avoid signal, and entry, stop and targets (1R and 2R). Read only: it places no orders. Use the Trade Desk in Intraday mode to trade it. `intraday.py` holds the maths; `broker.intraday()` fetches the candles.

## New-stock alerts (F&O scan)
`fno_scan.watch()` rescans in the background whenever the bhavcopy folder changes (and every few hours). A stock that newly passes the trend template, or is newly added to `fno_stocks.txt`, is sent through the same Telegram/email settings as your other alerts and gets a "New" tag on the F&O Scan page. The first run only records the current list. State is in `fno_seen.json`; delete it to start over. Set `FNO_WATCH=0` to turn the watcher off.
Each newly passing stock is also queued for the Screener automatically (same trend-template check as the Add-stock box; it is added with levels only if it qualifies, and needs a 5paisa login to be checked). Set `FNO_AUTOADD=0` to turn that off.

## New listings
`new_listings.py` watches the bhavcopy folder. A recent listing (inside `SCAN_IPO_DAYS`) that meets the same IPO criteria as the daily scan (relaxed template, RS >= `SCAN_MIN_RS`, liquidity) is added to the Screener automatically, with levels and the IPO tag, and you get an alert. A listing is first checked once it has 30 trading days of data. The first run only records the ones already passing. State is in `new_listings_seen.json`. Set `LISTING_WATCH=0` to turn it off.

## Commodities (NSE commodity futures)
Page "Commodities" (`GET /api/commodity`, `/api/commodity/log`). Takes the front-month contract of each NSE commodity from the commodity bhavcopy, reads its 5paisa daily candles, applies a relaxed Minervini trend read (futures are too short-lived for a 200-day average), shows swing and intraday levels, a chart and formation, and lots from your risk rule, SPAN margin and `COMMODITY_MAX_LOTS` (default 1). `COMMODITY_AUTO=off|alert|dry` (default dry): the engine logs "would buy" signals and alerts you; it never sends an order. Candles use exchange/segment `COMMODITY_EXCH`/`COMMODITY_ETYPE` (default N/D): confirm these against your 5paisa scrip master. Live commodity ordering is not built.


## Archive (old exchange files)
The Archive page reads files from `archive/`: the BSE equity file (`EQDDMMYY.CSV`), the legacy BSE F&O bhavcopy and the BCX commodity market statistics. Upload from the page; the kind is detected from the header. A legacy BSE F&O upload is also converted and saved into `bsefo/`, so it shows in the BSE F&O tab. That file has no option close (its Close column is the underlying level), so option prices there are the day's open and approximate; lot sizes are assumed (SENSEX 10, BANKEX 15). The Minervini scan does not read `archive/`.


## Obsidian journal
Trade events (order accepted/filled, stop placed/hit, dry-run orders, F&O and commodity signals, one-click futures) are appended to a daily note `<vault>/Trade Journal/YYYY-MM-DD.md` with `[[SYMBOL]]` links and `#dry-run` tags. Set `OBSIDIAN_VAULT` in `.env` if your vault is elsewhere (default is the GrowthStockAlpha vault); `JOURNAL_DIR` changes the folder; `JOURNAL=off` disables it. The vault folder must already exist. Check `/api/journal/status`. Journalling never blocks a trade.

The journal also writes one `CLOSED` line per trade (stop-out, target exit, dry-run stop) with entry, exit, quantity and approximate P&L. Exit is the stop or target level, not the broker fill.

## F&O adds are auto-traded with a trailing stop
A stock added to the Screener from the F&O scan (automatically, or with the Add button) is saved with Auto on and a trailing stop of `FNO_TRAIL_PCT` percent (default 5) below the highest price after the entry fills. Set `FNO_AUTOTRADE=0` to stop the automatic adds from switching Auto on. The existing auto-trader still decides everything else: `AUTOTRADE` mode (dry unless you set it to live), `MAX_RISK_PCT`, `MAX_ORDER_VALUE`, max trades and daily loss limit, T1/T2 exits. Nothing else was changed. Turn Auto off for any pick in the Auto column.

## BSE commodities merged with NSE
The NSE Commodity page also reads `bseco/BhavCopy_BSE_CO_0_0_0_YYYYMMDD_F_0000.csv` (same column layout as the NSE file; upload it on that page). Futures and options carry an Exch column and the option chain has an NSE/BSE choice per commodity. Instrument types are told apart by their last letter (F future, O option). Auto-trading, the Commodities scan and charts still use NSE contracts only, because 5paisa candles and orders for BSE commodity contracts are not set up. The old BCX statistics file lives on the Archive page.


## Trailing stops: intraday and futures
- Auto-trader, Intraday picks: trailing distance is half the daily ATR as a percent of price, between 0.6% and 2% (`INTRADAY_TRAIL_PCT`, default 1%, is used when there is no ATR). Swing picks keep their own `trail_pct` (5% for F&O-scan adds).
- Intraday trailing now runs until the 15:15 square-off when auto square-off is on, otherwise until `TRAIL_END_INTRADAY` (default 15:25) instead of stopping at 15:20.
- One-click futures BUY (F&O and commodity): once accepted, the dashboard waits for the fill, places a stop-loss at the broker (`FUT_STOP_PCT`, default 2% below entry, or a `stop` in the request) and trails it `FUT_TRAIL_PCT` (default 1.5%) below the high. It uses the futures exchange/segment for the stop, the trail price check and the square-off sell. SELL (short) orders still get no automatic stop. Dry-run sends nothing.

## Options ATM / ITM / OTM (F&O stocks, NSE and BSE)

The **Options ATM** page takes a stock, exchange (NSE or BSE), CE or PE and an expiry (nearest one with at least `OPT_MIN_DAYS` left by default). It reads the spot price and the listed strikes, then shows ITM2, ITM1, ATM, OTM1 and OTM2 with live premium, lot size and cost per lot. **Buy 1 lot** places a limit order about 1% through the premium, then a stop-loss `OPT_STOP_PCT` (default 0.5%) below the entry premium and a take profit `OPT_TP_PCT` (default 2%) above it. `OPT_TRAIL_PCT` (default 0 = off) adds a trailing stop instead of the fixed one. A 0.5% stop on an option premium is only a few ticks, so normal price noise can stop you out quickly. Orders respect `MAX_ORDER_VALUE` and `MAX_RISK_PCT`.

Automatic: when the F&O engine logs a would-buy signal, `options_auto` buys one lot of the `OPT_MONEY` level (default ATM) on `OPT_EXCH` (N or B), up to `OPT_MAX_TRADES` a day. `OPT_AUTO` is `off`, `dry` (default, logs only) or `live` (sends orders; needs `LIVE_TRADING=yes`). Long options only, never selling. Unverified: BSE option scrip-master naming and lot-size columns. Check with a dry run first.

## Intraday auto buy / sell (`#/intraday`)

Click **Auto** on a scan row, check Buy at / Stop / Sell at, then **Arm rule**. When the price reaches Buy at the app buys (Intraday limit, sized from `MAX_RISK_PCT`), places the stop, and sells everything when the price reaches Sell at. 09:20-15:10 IST, today only, one trade per rule, no chasing more than `INTRA_CHASE_PCT` (0.5) past Buy at.
`INTRA_AUTO=off|dry|live` (default dry: logs only; live also needs `LIVE_TRADING=yes`), `INTRA_MAX_RULES` (5). Rules are kept in `intraday_rules.json`. The dashboard must stay running for rules to fire.

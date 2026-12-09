// Watches live prices for the day's intraday picks (cash segment, plus stock futures if you give lot sizes)
// and sends entry / stop / target / square-off alerts to Telegram and email. It only alerts: it never places orders.
//
// Turn on by setting INTRADAY_CAPITAL in .env. Optional:
//   INTRADAY_RISK_PERCENT (default 0.5)  INTRADAY_LEVERAGE (default 5, your MIS leverage)
//   FNO_LOT_SIZES='{"TITAN":175,"TI":2800}'  FNO_MARGIN_PERCENT (default 15)   <- only stocks you list get a futures line
//   FNO_PICK_COUNT (default 3): extra picks chosen only from the stocks in FNO_LOT_SIZES, shown as "F&O"
//   INTRADAY_MONITOR_START="09:10" (IST)
import type { MinerviniTradeSetup } from '../types';
import type { MarketTick } from '../engine/marketData/realtimeTypes';
import { pickIntradayByCap, pickIntradayFromList } from '../utils/dailyPicks';
import { IntradayEvent, IntradayWatcher, WatchPlan } from '../engine/intraday/intradayWatcher';
import { sizeIntradayCash } from '../engine/risk/intradayCash';
import { sizeFuturesIntraday } from '../engine/risk/futuresIntraday';
import { sendTelegramAlert, telegramAlertsConfigured } from './telegramAlertService';
import { emailAlertsConfigured, sendEmailAlert } from './emailAlertService';

const num = (name: string, dflt: number) => { const v = Number(process.env[name]); return Number.isFinite(v) && v > 0 ? v : dflt; };

export function intradayMonitorEnabled(): boolean { return num('INTRADAY_CAPITAL', 0) > 0; }

function lotSizes(): Record<string, number> {
  try { return JSON.parse(process.env.FNO_LOT_SIZES || '{}'); } catch { return {}; }
}

export type PlanInput = { ticker: string; cap: string; entry: number; stop: number; target1: number; target2: number };

/** Cash and (when a lot size is listed) futures sizing for one plan. */
export function sizePlan(p: PlanInput) {
  const capital = num('INTRADAY_CAPITAL', 0), riskPercent = num('INTRADAY_RISK_PERCENT', 0.5), leverage = num('INTRADAY_LEVERAGE', 5);
  const cash = sizeIntradayCash({ capital, riskPercent, leverage, ...p });
  const lot = lotSizes()[p.ticker];
  const futures = lot ? { lotSize: lot, ...sizeFuturesIntraday({ capital, riskPercent, lotSize: lot, marginPercent: num('FNO_MARGIN_PERCENT', 15), ...p }) } : null;
  return { cash, futures };
}

export interface SnapshotRow extends PlanInput {
  cashSize: ReturnType<typeof sizePlan>['cash'];
  futuresSize: ReturnType<typeof sizePlan>['futures'];
  status: 'WATCHING' | IntradayEvent['type'];
  lastPrice: number | null;
  events: { type: IntradayEvent['type']; price: number; time: string }[];
}
let snapshot: { enabled: boolean; asOf: string | null; rows: SnapshotRow[] } = { enabled: false, asOf: null, rows: [] };

/** What the dashboard shows: today's plans, sizes, live price and the signals so far. */
export function getIntradaySnapshot() { return { ...snapshot, enabled: intradayMonitorEnabled() }; }

/** One text block describing the plan with quantities, margin and estimated charges. */
export function describePlan(p: PlanInput): string {
  const lines = [`${p.cap}: <b>${p.ticker}</b> buy above ₹${p.entry.toFixed(2)} · SL ₹${p.stop.toFixed(2)} · T ₹${p.target1.toFixed(2)} / ₹${p.target2.toFixed(2)}`];
  const { cash: c, futures: f } = sizePlan(p);
  lines.push(c.quantity
    ? `  Cash (MIS): ${c.quantity} shares · margin ₹${c.marginRequired.toFixed(0)} · loss at stop ₹${c.lossAtStop.toFixed(0)} · profit T1 ₹${c.profitAtTarget1.toFixed(0)} / T2 ₹${c.profitAtTarget2.toFixed(0)} (after est. charges)`
    : '  Cash (MIS): skip, risk budget too small for even one share');
  if (f) {
    const lot = f.lotSize;
    lines.push(f.lots
      ? `  Futures: ${f.lots} lot(s) of ${lot} · margin ₹${f.marginRequired.toFixed(0)} · loss at stop ₹${f.lossAtStop.toFixed(0)} · profit T1 ₹${f.profitAtTarget1.toFixed(0)} / T2 ₹${f.profitAtTarget2.toFixed(0)}`
      : `  Futures: skip, one lot of ${lot} risks more than your budget`);
  }
  return lines.join('\n');
}

const EVENT_TEXT: Record<IntradayEvent['type'], string> = {
  ENTRY: 'ENTRY triggered: price is above the entry and the 15-minute opening range',
  SKIPPED_CHASE: 'SKIP: price jumped more than 1% past the entry, do not chase',
  STOP: 'STOP hit: exit now',
  TARGET1: 'TARGET 1 hit: consider booking part and trailing the stop to entry',
  TARGET2: 'TARGET 2 hit: exit the rest',
  SQUARE_OFF: 'SQUARE OFF: it is 15:15, close the position',
  NO_ENTRY_CLOSE: 'NO ENTRY: the entry never triggered in time (cut-off 14:30)'
};

async function notify(subject: string, message: string): Promise<void> {
  await Promise.all([
    telegramAlertsConfigured() ? sendTelegramAlert(message).then(r => { if (!r.ok) console.error('[intraday] Telegram failed:', r.error); }) : null,
    emailAlertsConfigured() ? sendEmailAlert(subject, message).then(r => { if (!r.ok) console.error('[intraday] email failed:', r.error); }) : null
  ]);
}

const IST = 5 * 60 + 30;
function msUntilNextStart(): number {
  const m = /^(\d{1,2}):(\d{2})$/.exec((process.env.INTRADAY_MONITOR_START || '09:10').trim());
  const hour = m ? Math.min(23, +m[1]) : 9, minute = m ? Math.min(59, +m[2]) : 10;
  for (let add = 0; add < 8; add++) {
    const ist = new Date(Date.now() + IST * 60000 + add * 86400000);
    const dow = ist.getUTCDay();
    if (dow === 0 || dow === 6) continue;
    const t = Date.UTC(ist.getUTCFullYear(), ist.getUTCMonth(), ist.getUTCDate(), hour, minute) - IST * 60000;
    if (t > Date.now()) return t - Date.now();
  }
  return 86400000;
}

/**
 * Every weekday at INTRADAY_MONITOR_START: run the screener, pick one intraday stock per cap, announce the plans
 * with sizes, then watch live ticks until the day's watchers are done. Does nothing unless INTRADAY_CAPITAL is set.
 */
export function startIntradayMonitor(
  feed: { onTick(cb: (t: MarketTick) => void): () => void },
  runScreener: () => Promise<{ results: MinerviniTradeSetup[] }>
): void {
  if (!intradayMonitorEnabled()) { console.log('[intraday] Off: set INTRADAY_CAPITAL in .env to turn on.'); return; }
  let watcher: IntradayWatcher | null = null;
  let detail = new Map<string, string>();
  feed.onTick(t => {
    if (!watcher || t.exchange !== 'NSE') return;
    const row = snapshot.rows.find(r => r.ticker === t.symbol);
    if (row) row.lastPrice = t.price;
    for (const e of watcher.onTick(t.symbol, t.price, new Date().toISOString())) {   // server clock, so tick timestamp formats cannot skew the IST rules
      if (row) { row.status = e.type; row.events.push({ type: e.type, price: e.price, time: e.time }); }
      void notify(`${e.type} ${e.ticker}`, `<b>${e.ticker}</b> @ ₹${e.price.toFixed(2)}\n${EVENT_TEXT[e.type]}${e.type === 'ENTRY' ? '\n' + (detail.get(e.ticker) ?? '') : ''}`);
    }
  });

  const run = async () => {
    try {
      const { results } = await runScreener();
      const capPicks = pickIntradayByCap(results).flatMap(({ cap, plan }) => (plan ? [{ cap, plan }] : []));
      // Extra picks chosen only from your F&O list (FNO_LOT_SIZES), skipping stocks already picked above.
      const taken = new Set(capPicks.map(p => p.plan.ticker));
      const fnoPicks = pickIntradayFromList(results, Object.keys(lotSizes()), num('FNO_PICK_COUNT', 3) + taken.size)
        .filter(plan => !taken.has(plan.ticker)).slice(0, num('FNO_PICK_COUNT', 3)).map(plan => ({ cap: 'F&O', plan }));
      const picks = [...capPicks, ...fnoPicks];
      const plans: WatchPlan[] = picks.map(({ plan }) => ({ ticker: plan.ticker, entry: plan.entry, stop: plan.stop, target1: plan.target1, target2: plan.target2 }));
      detail = new Map(picks.map(({ cap, plan }) => [plan.ticker, describePlan({ cap, ...plan })]));
      watcher = new IntradayWatcher(plans);
      snapshot = {
        enabled: true, asOf: new Date().toISOString(),
        rows: picks.map(({ cap, plan }) => {
          const base = { ticker: plan.ticker, cap, entry: plan.entry, stop: plan.stop, target1: plan.target1, target2: plan.target2 };
          const s = sizePlan(base);
          return { ...base, cashSize: s.cash, futuresSize: s.futures, status: 'WATCHING' as const, lastPrice: null, events: [] };
        })
      };
      const body = picks.length ? picks.map(({ cap, plan }) => describePlan({ cap, ...plan })).join('\n') : 'No intraday trade qualifies today.';
      await notify('Intraday cash and F&O plan', `⏱️ <b>Intraday plan</b> (alerts only, no orders are placed)\n${body}\nCharges are estimates; check lot size and margin with your broker.`);
    } catch (e) { console.error('[intraday] Plan failed:', e); }
    finally { setTimeout(run, msUntilNextStart()); }
  };
  setTimeout(run, msUntilNextStart());
  console.log('[intraday] Monitor armed.');
}

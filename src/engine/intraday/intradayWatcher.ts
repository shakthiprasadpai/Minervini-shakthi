/**
 * Turns live prices into entry / stop / target / square-off signals for one-session cash trades.
 * Pure and time-driven: feed it ticks, it returns the events that just happened. It never places orders.
 *
 * Rules (IST):
 *  - 09:15-09:30 builds the opening range; no entries yet.
 *  - Entry: price trades at or above the plan's entry AND above the opening-range high, from 09:30 to 14:30.
 *  - Skip: if price is already more than MAX_CHASE_PCT above the entry when first seen, do not chase.
 *  - Exit alerts: stop, target 1, target 2.
 *  - 15:15: square-off reminder for any open trade; after 15:15 no signals.
 */
export interface WatchPlan { ticker: string; entry: number; stop: number; target1: number; target2: number }

export type IntradayEventType = 'ENTRY' | 'SKIPPED_CHASE' | 'STOP' | 'TARGET1' | 'TARGET2' | 'SQUARE_OFF' | 'NO_ENTRY_CLOSE';
export interface IntradayEvent { type: IntradayEventType; ticker: string; price: number; time: string }

export const OPEN_MIN = 9 * 60 + 15;
export const RANGE_END_MIN = 9 * 60 + 30;
export const LAST_ENTRY_MIN = 14 * 60 + 30;
export const SQUARE_OFF_MIN = 15 * 60 + 15;
export const MAX_CHASE_PCT = 1;

type Phase = 'WATCHING' | 'OPEN' | 'DONE';
interface State { plan: WatchPlan; phase: Phase; orHigh: number; orLow: number; t1Done: boolean; day: string }

/** Minutes since midnight and calendar day in IST for an ISO timestamp. */
export function istParts(iso: string): { minutes: number; day: string } {
  const d = new Date(new Date(iso).getTime() + 19800000);
  return { minutes: d.getUTCHours() * 60 + d.getUTCMinutes(), day: d.toISOString().slice(0, 10) };
}

export class IntradayWatcher {
  private states = new Map<string, State>();

  constructor(plans: WatchPlan[]) {
    for (const plan of plans) this.states.set(plan.ticker, { plan, phase: 'WATCHING', orHigh: 0, orLow: Infinity, t1Done: false, day: '' });
  }

  tickers(): string[] { return [...this.states.keys()]; }

  /** Feed one live price. Returns the events it triggers (usually none). */
  onTick(ticker: string, price: number, iso: string): IntradayEvent[] {
    const s = this.states.get(ticker);
    if (!s || !(price > 0)) return [];
    const { minutes, day } = istParts(iso);
    if (s.day && s.day !== day) return [];          // a watcher is for one session only
    s.day = day;
    const ev = (type: IntradayEventType): IntradayEvent => ({ type, ticker, price, time: iso });
    const out: IntradayEvent[] = [];
    if (minutes < OPEN_MIN) return out;

    if (minutes < RANGE_END_MIN) {                   // opening range
      s.orHigh = Math.max(s.orHigh, price); s.orLow = Math.min(s.orLow, price);
      return out;
    }
    if (s.phase === 'DONE') return out;

    if (s.phase === 'WATCHING') {
      if (minutes >= SQUARE_OFF_MIN || minutes > LAST_ENTRY_MIN) { s.phase = 'DONE'; out.push(ev('NO_ENTRY_CLOSE')); return out; }
      if (price >= s.plan.entry && price > s.orHigh) {
        if (price > s.plan.entry * (1 + MAX_CHASE_PCT / 100)) { s.phase = 'DONE'; out.push(ev('SKIPPED_CHASE')); return out; }
        s.phase = 'OPEN'; out.push(ev('ENTRY'));
      }
      return out;
    }

    // phase OPEN
    if (price <= s.plan.stop) { s.phase = 'DONE'; out.push(ev('STOP')); return out; }
    if (minutes >= SQUARE_OFF_MIN) { s.phase = 'DONE'; out.push(ev('SQUARE_OFF')); return out; }
    if (price >= s.plan.target2) { s.phase = 'DONE'; if (!s.t1Done) out.push(ev('TARGET1')); out.push(ev('TARGET2')); return out; }
    if (!s.t1Done && price >= s.plan.target1) { s.t1Done = true; out.push(ev('TARGET1')); }
    return out;
  }
}

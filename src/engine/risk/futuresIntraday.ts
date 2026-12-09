import { ChargeRates } from './intradayCash';

/**
 * Sizing and cost estimates for intraday STOCK FUTURES (F&O segment), driven by the same entry/stop/targets
 * as the cash plan on the underlying share. You must supply the lot size and margin %: lot sizes are revised
 * by the exchange and margins differ by stock and broker, so read them from your broker's contract list and
 * margin calculator. Charge rates are estimates. Options are not covered here.
 */
export interface FuturesChargeRates extends Omit<ChargeRates, 'sttSellPct' | 'exchangePct' | 'stampBuyPct'> {
  sttSellPct: number; exchangePct: number; stampBuyPct: number;
}
export const DEFAULT_FUTURES_CHARGES: FuturesChargeRates = {
  brokeragePerOrder: 20, sttSellPct: 0.02, exchangePct: 0.00173, sebiPct: 0.0001, stampBuyPct: 0.002, gstPct: 18
};

export function estimateFuturesCharges(qty: number, buy: number, sell: number, rates: FuturesChargeRates = DEFAULT_FUTURES_CHARGES): number {
  if (!(qty > 0) || !(buy > 0) || !(sell > 0)) return 0;
  const buyValue = qty * buy, sellValue = qty * sell, turnover = buyValue + sellValue;
  const brokerage = 2 * rates.brokeragePerOrder;
  const exchange = turnover * rates.exchangePct / 100, sebi = turnover * rates.sebiPct / 100;
  const gst = (brokerage + exchange + sebi) * rates.gstPct / 100;
  return Math.round((brokerage + exchange + sebi + gst + sellValue * rates.sttSellPct / 100 + buyValue * rates.stampBuyPct / 100) * 100) / 100;
}

export interface FuturesSizeInput {
  capital: number; riskPercent: number;
  lotSize: number;          // shares per lot, from the contract list
  marginPercent: number;    // intraday margin as % of contract value, e.g. 12
  entry: number; stop: number; target1: number; target2: number;   // underlying price levels
  rates?: FuturesChargeRates;
}
export interface FuturesSize {
  lots: number; quantity: number; limitedBy: 'risk' | 'margin' | 'invalid';
  contractValue: number; marginRequired: number; lossAtStop: number; profitAtTarget1: number; profitAtTarget2: number;
}

const r2 = (n: number) => Math.round(n * 100) / 100;

/** Whole lots only. Zero lots means the risk budget or capital cannot afford even one lot: skip the trade. */
export function sizeFuturesIntraday(i: FuturesSizeInput): FuturesSize {
  const none: FuturesSize = { lots: 0, quantity: 0, limitedBy: 'invalid', contractValue: 0, marginRequired: 0, lossAtStop: 0, profitAtTarget1: 0, profitAtTarget2: 0 };
  if (!(i.capital > 0) || !(i.riskPercent > 0) || !(i.lotSize >= 1) || !(i.marginPercent > 0) || !(i.entry > i.stop) || !(i.stop > 0)) return none;
  const riskCash = i.capital * i.riskPercent / 100;
  const lotValue = i.lotSize * i.entry;
  const lotMargin = lotValue * i.marginPercent / 100;
  const byRisk = Math.floor(riskCash / (i.lotSize * (i.entry - i.stop)));
  const byMargin = Math.floor(i.capital / lotMargin);
  let lots = Math.min(byRisk, byMargin);
  const limitedBy = byRisk <= byMargin ? 'risk' : 'margin';
  const loss = (l: number) => l * i.lotSize * (i.entry - i.stop) + estimateFuturesCharges(l * i.lotSize, i.entry, i.stop, i.rates);
  while (lots > 0 && loss(lots) > riskCash) lots--;
  if (lots < 1) return { ...none, limitedBy };
  const q = lots * i.lotSize;
  const profit = (t: number) => r2(q * (t - i.entry) - estimateFuturesCharges(q, i.entry, t, i.rates));
  return { lots, quantity: q, limitedBy, contractValue: r2(q * i.entry), marginRequired: r2(lots * lotMargin), lossAtStop: r2(loss(lots)), profitAtTarget1: profit(i.target1), profitAtTarget2: profit(i.target2) };
}

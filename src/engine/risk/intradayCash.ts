/**
 * Sizing and cost estimates for intraday trades in the cash segment (MIS, shares only, no futures or options).
 * Charge rates are ESTIMATES for NSE equity intraday and change over time: check your broker's brokerage
 * calculator and override with the options below.
 */
export interface ChargeRates {
  brokeragePerOrder: number;   // flat Rs per executed order
  sttSellPct: number;          // % of sell value
  exchangePct: number;         // % of turnover, both sides
  sebiPct: number;             // % of turnover, both sides
  stampBuyPct: number;         // % of buy value
  gstPct: number;              // % on brokerage + exchange + SEBI
}

export const DEFAULT_CHARGES: ChargeRates = {
  brokeragePerOrder: 20, sttSellPct: 0.025, exchangePct: 0.00297, sebiPct: 0.0001, stampBuyPct: 0.003, gstPct: 18
};

/** Estimated total charges in Rs for buying `qty` at `buy` and selling at `sell` the same day. */
export function estimateIntradayCharges(qty: number, buy: number, sell: number, rates: ChargeRates = DEFAULT_CHARGES): number {
  if (!(qty > 0) || !(buy > 0) || !(sell > 0)) return 0;
  const buyValue = qty * buy, sellValue = qty * sell, turnover = buyValue + sellValue;
  const brokerage = 2 * rates.brokeragePerOrder;
  const exchange = turnover * rates.exchangePct / 100;
  const sebi = turnover * rates.sebiPct / 100;
  const gst = (brokerage + exchange + sebi) * rates.gstPct / 100;
  const total = brokerage + exchange + sebi + gst + sellValue * rates.sttSellPct / 100 + buyValue * rates.stampBuyPct / 100;
  return Math.round(total * 100) / 100;
}

export interface IntradaySizeInput {
  capital: number;        // your own cash in the account
  riskPercent: number;    // max loss at the stop as % of capital, e.g. 0.5
  leverage: number;       // MIS leverage your broker gives on this stock, e.g. 5 (1 = no leverage)
  entry: number; stop: number; target1: number; target2: number;
  rates?: ChargeRates;
}

export interface IntradaySize {
  quantity: number;
  limitedBy: 'risk' | 'margin' | 'invalid';
  positionValue: number;
  marginRequired: number;
  /** Loss if the stop is hit, charges included. */
  lossAtStop: number;
  /** Profit at each target after charges. */
  profitAtTarget1: number;
  profitAtTarget2: number;
}

const r2 = (n: number) => Math.round(n * 100) / 100;

export function sizeIntradayCash(i: IntradaySizeInput): IntradaySize {
  const none: IntradaySize = { quantity: 0, limitedBy: 'invalid', positionValue: 0, marginRequired: 0, lossAtStop: 0, profitAtTarget1: 0, profitAtTarget2: 0 };
  if (!(i.capital > 0) || !(i.riskPercent > 0) || !(i.leverage >= 1) || !(i.entry > i.stop) || !(i.stop > 0)) return none;
  const riskCash = i.capital * i.riskPercent / 100;
  const byRisk = Math.floor(riskCash / (i.entry - i.stop));
  const byMargin = Math.floor(i.capital * i.leverage / i.entry);
  let quantity = Math.min(byRisk, byMargin);
  const limitedBy = byRisk <= byMargin ? 'risk' : 'margin';
  // Charges add to the loss at the stop, so shrink until the all-in loss fits the risk budget.
  const loss = (q: number) => q * (i.entry - i.stop) + estimateIntradayCharges(q, i.entry, i.stop, i.rates);
  while (quantity > 0 && loss(quantity) > riskCash) quantity--;
  if (quantity < 1) return { ...none, limitedBy };
  const profit = (t: number) => r2(quantity * (t - i.entry) - estimateIntradayCharges(quantity, i.entry, t, i.rates));
  return {
    quantity, limitedBy,
    positionValue: r2(quantity * i.entry),
    marginRequired: r2(quantity * i.entry / i.leverage),
    lossAtStop: r2(loss(quantity)),
    profitAtTarget1: profit(i.target1),
    profitAtTarget2: profit(i.target2)
  };
}

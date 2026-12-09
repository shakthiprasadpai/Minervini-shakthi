import { createEodProvider, createFivePaisaProvider, createXtsProvider } from '../engine';
import { fivePaisaAuth } from './fivePaisaAuthService';
import { fivePaisaScripMaster } from './scripMasterScheduler';
import type { MarketDataProvider } from '../engine/marketData/types';

export type ProviderName = '5paisa' | 'xts' | 'eod';

/** 5paisa unless MARKET_DATA_PROVIDER=xts or eod (end-of-day bhavcopy/Yahoo data, no broker login). */
export const providerName = (): ProviderName => {
  const v = (process.env.MARKET_DATA_PROVIDER || '').trim().toLowerCase();
  return v === 'xts' ? 'xts' : v === 'eod' ? 'eod' : '5paisa';
};

let fivePaisa: MarketDataProvider | null = null;
let eod: MarketDataProvider | null = null;

/** Daily history and quotes for the screener and backtest. */
export function getMarketDataProvider(): MarketDataProvider {
  if (providerName() === 'xts') return createXtsProvider();
  if (providerName() === 'eod') return (eod ??= createEodProvider());
  fivePaisa ??= createFivePaisaProvider({
    getToken: () => fivePaisaAuth.getAccessToken() ?? null,
    lookup: (exchange, symbol) => fivePaisaScripMaster.get(exchange, symbol)
  });
  return fivePaisa;
}

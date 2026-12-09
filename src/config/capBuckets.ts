export const CAP_BUCKETS = ['Large', 'Mid', 'Small', 'Micro', 'Nano'] as const;
export type CapBucket = (typeof CAP_BUCKETS)[number];

/**
 * Stocks outside the Nifty 100 that the screener should also read, by market-cap bucket
 * (Rs crore: Large 1,00,000+, Mid 20,000-1,00,000, Small 5,000-20,000, Micro 1,000-5,000, Nano under 1,000).
 * A hand-kept snapshot from December 2026: prices move stocks between buckets, so review it now and then.
 */
export const CAP_WATCHLIST: Record<CapBucket, string[]> = {
  Large: ['LAURUSLABS'],
  Mid: ['STARHEALTH', 'AETHER', 'ACUTAAS', 'NAVINFLUOR', 'SAILIFE'],
  Small: ['TI', 'MAXESTATES', 'MARINE', 'PGIL', 'SHARDAMOTR'],
  Micro: ['NRBBEARING', 'AARTIDRUGS', 'MENONBE', 'ALICON'],
  Nano: ['ARIES', 'BHATIA']
};

/** The bucket for a ticker, or null if it is neither on the watchlist nor in the large-cap list. */
export function capBucketOf(ticker: string, largeCaps: readonly string[]): CapBucket | null {
  const listed = CAP_BUCKETS.find(b => CAP_WATCHLIST[b].includes(ticker));
  return listed ?? (largeCaps.includes(ticker) ? 'Large' : null);
}

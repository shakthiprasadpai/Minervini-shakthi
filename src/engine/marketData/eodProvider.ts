import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { PricePoint } from '../../types';
import { MarketDataProvider } from './types';
import { derive } from './httpProvider';

/**
 * End-of-day market data with no broker login.
 *
 * Sources, in this order of priority per date:
 *   1. NSE bhavcopy CSV files (new UDiFF format, BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv) found in
 *      EOD_BHAVCOPY_DIR (your existing folder) and in <EOD_DATA_DIR>/bhavcopy (files this provider downloads).
 *   2. Recent bhavcopy days downloaded from nsearchives.nseindia.com on first use (last EOD_SYNC_DAYS days).
 *   3. Yahoo Finance daily history (2 years) for any stock with fewer than MIN_BARS bars, so the 200-day
 *      averages have enough history. Bhavcopy bars override Yahoo bars on the same date.
 *
 * Caveat: bhavcopy prices are unadjusted; Yahoo prices are split-adjusted. A stock that split inside the
 * window can show a one-day jump where the two sources meet.
 */
export type Bar = { date: string; open: number; high: number; low: number; close: number; volume: number };
type Index = Map<string, Map<string, Bar>>;

export interface EodOptions {
  dataDir?: string;
  bhavcopyDir?: string;
  syncDays?: number;
  yahoo?: boolean;
  log?: (message: string) => void;
}

const MIN_BARS = 260;
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36';
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));
const isoFromYmd = (ymd: string) => `${ymd.slice(0, 4)}-${ymd.slice(4, 6)}-${ymd.slice(6, 8)}`;
const BHAV_NAME = /BhavCopy_NSE_CM_.*?(\d{8})_F_\d+\.csv$/i;

export function parseCsvLine(line: string): string[] {
  const out: string[] = [];
  let cur = '';
  let quoted = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (quoted) {
      if (ch === '"') {
        if (line[i + 1] === '"') { cur += '"'; i++; } else quoted = false;
      } else cur += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ',') { out.push(cur); cur = ''; }
    else cur += ch;
  }
  out.push(cur);
  return out.map(s => s.trim());
}

/** Adds the EQ-series rows of one bhavcopy file to the index. Returns how many rows were added. */
export function ingestBhavcopyText(text: string, fallbackDate: string, index: Index): number {
  const lines = text.split(/\r?\n/);
  if (lines.length < 2) return 0;
  const head = parseCsvLine(lines[0]);
  const col = (name: string) => head.indexOf(name);
  const [iSym, iSer, iO, iH, iL, iC, iV, iD] =
    ['TckrSymb', 'SctySrs', 'OpnPric', 'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TradDt'].map(col);
  if ([iSym, iSer, iO, iH, iL, iC, iV].some(i => i < 0)) return 0;
  let added = 0;
  for (let n = 1; n < lines.length; n++) {
    if (!lines[n]) continue;
    const f = parseCsvLine(lines[n]);
    if (f[iSer] !== 'EQ') continue;
    const close = +f[iC];
    if (!(close > 0)) continue;
    const date = iD >= 0 && /^\d{4}-\d{2}-\d{2}$/.test(f[iD]) ? f[iD] : fallbackDate;
    const bar: Bar = { date, open: +f[iO] || close, high: +f[iH] || close, low: +f[iL] || close, close, volume: +f[iV] || 0 };
    let bySymbol = index.get(f[iSym]);
    if (!bySymbol) index.set(f[iSym], (bySymbol = new Map()));
    bySymbol.set(date, bar);
    added++;
  }
  return added;
}

/** Extracts the first file of a .zip held in memory (deflate or stored), using the central directory sizes. */
export function unzipFirst(buf: Buffer): string {
  let eocd = -1;
  for (let i = buf.length - 22; i >= Math.max(0, buf.length - 70000); i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error('Not a zip file');
  const cd = buf.readUInt32LE(eocd + 16);
  if (buf.readUInt32LE(cd) !== 0x02014b50) throw new Error('Bad zip directory');
  const method = buf.readUInt16LE(cd + 10);
  const compressedSize = buf.readUInt32LE(cd + 20);
  const localOffset = buf.readUInt32LE(cd + 42);
  if (buf.readUInt32LE(localOffset) !== 0x04034b50) throw new Error('Bad zip entry');
  const start = localOffset + 30 + buf.readUInt16LE(localOffset + 26) + buf.readUInt16LE(localOffset + 28);
  const data = buf.subarray(start, start + compressedSize);
  if (method === 0) return data.toString('utf8');
  if (method === 8) return zlib.inflateRawSync(data).toString('utf8');
  throw new Error(`Unsupported zip method ${method}`);
}

async function downloadBhavcopy(ymd: string): Promise<{ text?: string; notFound: boolean }> {
  const url = `https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_${ymd}_F_0000.csv.zip`;
  const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: '*/*', Referer: 'https://www.nseindia.com/' } });
  if (!r.ok) return { notFound: r.status === 404 };
  return { text: unzipFirst(Buffer.from(await r.arrayBuffer())), notFound: false };
}

// Index names the app may use as a relative-strength benchmark -> Yahoo's index symbols.
const INDEX_ALIASES: Record<string, string> = {
  NIFTY: '^NSEI', NIFTY50: '^NSEI', CNXNIFTY: '^NSEI',
  NIFTYBANK: '^NSEBANK', BANKNIFTY: '^NSEBANK', CNXBANK: '^NSEBANK',
  NIFTYIT: '^CNXIT', CNXIT: '^CNXIT',
  NIFTY500: '^CRSLDX', NIFTYNEXT50: '^NSMIDCP',
  SENSEX: '^BSESN', BSESENSEX: '^BSESN'
};

/** Yahoo symbol for a stock or index, e.g. INFY -> INFY.NS, "NIFTY 50" -> ^NSEI. */
export function yahooTickerFor(symbol: string, exchange: 'NSE' | 'BSE'): string {
  const alias = INDEX_ALIASES[symbol.toUpperCase().replace(/[^A-Z0-9]/g, '')];
  return alias ?? `${symbol}${exchange === 'BSE' ? '.BO' : '.NS'}`;
}

async function yahooBars(symbol: string, exchange: 'NSE' | 'BSE', cacheDir: string): Promise<Bar[]> {
  const today = new Date().toISOString().slice(0, 10);
  const cacheFile = path.join(cacheDir, `${symbol.replace(/[^A-Za-z0-9]/g, '_')}-${exchange}-${today}.json`);
  if (fs.existsSync(cacheFile)) return JSON.parse(fs.readFileSync(cacheFile, 'utf8'));
  await sleep(150);
  const ticker = yahooTickerFor(symbol, exchange);
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(ticker)}?range=2y&interval=1d`;
  const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'application/json' } });
  if (!r.ok) throw new Error(`Yahoo HTTP ${r.status} for ${ticker}`);
  const result = (await r.json())?.chart?.result?.[0];
  const stamps: number[] = result?.timestamp ?? [];
  const q = result?.indicators?.quote?.[0];
  if (!q) return [];
  const bars: Bar[] = [];
  stamps.forEach((t, i) => {
    const close = q.close?.[i];
    if (close == null || !(close > 0)) return;
    bars.push({
      date: new Date((t + 19800) * 1000).toISOString().slice(0, 10), // IST calendar day
      open: q.open?.[i] ?? close, high: q.high?.[i] ?? close, low: q.low?.[i] ?? close, close, volume: q.volume?.[i] ?? 0
    });
  });
  fs.writeFileSync(cacheFile, JSON.stringify(bars));
  return bars;
}

export function createEodProvider(opts: EodOptions = {}): MarketDataProvider {
  const dataDir = opts.dataDir ?? process.env.EOD_DATA_DIR ?? path.join(process.cwd(), 'data', 'eod');
  const extraDir = opts.bhavcopyDir ?? ((process.env.EOD_BHAVCOPY_DIR || '').trim() || undefined);
  const syncDays = opts.syncDays ?? (Number(process.env.EOD_SYNC_DAYS) || 10);
  const useYahoo = opts.yahoo ?? (process.env.EOD_YAHOO || 'true').toLowerCase() !== 'false';
  const log = opts.log ?? ((m: string) => console.log(`[eod] ${m}`));
  const bhavDir = path.join(dataDir, 'bhavcopy');
  const yahooDir = path.join(dataDir, 'yahoo');

  let ready: Promise<Index> | null = null;

  async function build(): Promise<Index> {
    fs.mkdirSync(bhavDir, { recursive: true });
    fs.mkdirSync(yahooDir, { recursive: true });
    const index: Index = new Map();
    const haveDates = new Set<string>();

    for (const dir of [extraDir, bhavDir]) {
      if (!dir || !fs.existsSync(dir)) continue;
      for (const name of fs.readdirSync(dir)) {
        const m = BHAV_NAME.exec(name);
        if (!m) continue;
        try {
          if (ingestBhavcopyText(fs.readFileSync(path.join(dir, name), 'utf8'), isoFromYmd(m[1]), index)) haveDates.add(m[1]);
        } catch (e) { log(`could not read ${name}: ${(e as Error).message}`); }
      }
    }
    log(`loaded ${haveDates.size} bhavcopy days from disk`);

    // Download recent weekdays we do not have yet. 404 = holiday / not published; remembered for older days.
    const now = new Date();
    for (let back = 0; back < syncDays; back++) {
      const d = new Date(now.getTime() - back * 86400000 + 19800000);
      const day = d.getUTCDay();
      if (day === 0 || day === 6) continue;
      const ymd = d.toISOString().slice(0, 10).replace(/-/g, '');
      const missingMarker = path.join(bhavDir, `${ymd}.missing`);
      if (haveDates.has(ymd) || fs.existsSync(missingMarker)) continue;
      try {
        const { text, notFound } = await downloadBhavcopy(ymd);
        if (text) {
          fs.writeFileSync(path.join(bhavDir, `BhavCopy_NSE_CM_0_0_0_${ymd}_F_0000.csv`), text);
          ingestBhavcopyText(text, isoFromYmd(ymd), index);
          log(`downloaded bhavcopy ${ymd}`);
        } else if (notFound && back >= 2) fs.writeFileSync(missingMarker, '');
      } catch (e) { log(`download ${ymd} failed: ${(e as Error).message}`); }
      await sleep(400);
    }
    return index;
  }

  const load = () => (ready ??= build());

  async function bars(ticker: string, exchange: 'NSE' | 'BSE' | 'MCX'): Promise<Bar[]> {
    if (exchange === 'MCX') throw new Error('EOD provider does not cover MCX');
    const index = await load();
    const own = exchange === 'NSE' ? index.get(ticker) : undefined;
    const merged = new Map<string, Bar>();
    if (useYahoo && (own?.size ?? 0) < MIN_BARS) {
      try { for (const b of await yahooBars(ticker, exchange, yahooDir)) merged.set(b.date, b); }
      catch (e) { if (!own?.size) throw e; }
    }
    if (own) for (const [date, b] of own) merged.set(date, b);
    if (!merged.size) throw new Error(`No EOD data for ${exchange}:${ticker}`);
    return [...merged.values()].sort((a, b) => a.date.localeCompare(b.date));
  }

  const toPoints = (rows: Bar[]): PricePoint[] =>
    derive(rows.map(b => ({ ...b, avgVolume20: 0, sma50: 0, sma150: 0, sma200: 0 })));

  return {
    async getDailyCandles(ticker, exchange) { return toPoints(await bars(ticker, exchange)); },
    async getQuote(ticker, exchange) {
      if (exchange === 'MCX' as string) throw new Error('EOD provider does not cover MCX');
      const rows = await bars(ticker, exchange);
      const last = rows[rows.length - 1];
      const prev = rows[rows.length - 2];
      return { close: last.close, volume: last.volume, changePercent: prev ? ((last.close - prev.close) / prev.close) * 100 : undefined };
    }
  };
}

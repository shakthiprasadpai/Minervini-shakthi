import test from 'node:test';
import assert from 'node:assert/strict';
import { CAP_WATCHLIST } from './capBuckets';
import { NIFTY_100, parseSymbols, screenerUniverse } from './screenerUniverse';

const full = () => [{ ticker: 'ZZZ', exchange: 'NSE' as const }];

test('parseSymbols: exchanges, defaults and blanks', () => {
  assert.deepEqual(parseSymbols('NSE:INFY, TCS ,, BSE:500325'), [
    { ticker: 'INFY', exchange: 'NSE' }, { ticker: 'TCS', exchange: 'NSE' }, { ticker: '500325', exchange: 'BSE' }
  ]);
  assert.deepEqual(parseSymbols(undefined), []);
  assert.deepEqual(parseSymbols('M&M'), [{ ticker: 'M&M', exchange: 'NSE' }]);
});

test('screenerUniverse: own list wins, then Nifty 100 plus cap watchlist by default, full market only when asked', () => {
  assert.deepEqual(screenerUniverse({ SCREENER_SYMBOLS: 'INFY' }, full), [{ ticker: 'INFY', exchange: 'NSE' }]);
  const dflt = screenerUniverse({ AUTO_UNIVERSE: 'true', REALTIME_MARKET_PROVIDER: '5paisa' }, full);
  const expected = new Set([...NIFTY_100, ...Object.values(CAP_WATCHLIST).flat()]).size;
  assert.equal(dflt.length, expected);
  assert.ok(dflt.some(x => x.ticker === 'NRBBEARING'));
  assert.equal(screenerUniverse({ SCREENER_FULL_MARKET: 'true', REALTIME_MARKET_PROVIDER: '5paisa' }, full)[0].ticker, 'ZZZ');
  assert.equal(screenerUniverse({ SCREENER_FULL_MARKET: 'true' }, full).length, expected);
});

test('NIFTY_100 has no duplicates and no blanks', () => {
  assert.equal(new Set(NIFTY_100).size, NIFTY_100.length);
  assert.ok(NIFTY_100.every(s => s.trim() === s && s.length > 0));
  assert.equal(NIFTY_100.length, 100);
});

test('screenerUniverse: stocks in FNO_LOT_SIZES are read too, bad JSON is ignored', () => {
  const u = screenerUniverse({ FNO_LOT_SIZES: '{"ZZFNO":100}' }, full);
  assert.ok(u.some(x => x.ticker === 'ZZFNO'));
  assert.equal(screenerUniverse({ FNO_LOT_SIZES: 'nope' }, full).some(x => x.ticker === 'ZZFNO'), false);
});

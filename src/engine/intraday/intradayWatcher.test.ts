import test from 'node:test';
import assert from 'node:assert/strict';
import { IntradayWatcher } from './intradayWatcher';

const plan = { ticker: 'AAA', entry: 100, stop: 98, target1: 104, target2: 106 };
// 2026-12-09 in IST: 09:20 = 03:50Z
const at = (h: number, m: number) => new Date(Date.UTC(2026, 11, 9, h, m) - 19800000).toISOString();
const types = (w: IntradayWatcher, ticker: string, price: number, h: number, m: number) => w.onTick(ticker, price, at(h, m)).map(e => e.type);

test('no entry during the opening range, entry after it above the range high', () => {
  const w = new IntradayWatcher([plan]);
  assert.deepEqual(types(w, 'AAA', 100.6, 9, 20), []);          // above entry but still in range
  assert.deepEqual(types(w, 'AAA', 100.3, 9, 31), []);          // below the range high of 100.6
  assert.deepEqual(types(w, 'AAA', 100.8, 9, 40), ['ENTRY']);
});

test('does not chase a price already far above the entry', () => {
  const w = new IntradayWatcher([plan]);
  assert.deepEqual(types(w, 'AAA', 99, 9, 20), []);
  assert.deepEqual(types(w, 'AAA', 102, 9, 35), ['SKIPPED_CHASE']);
  assert.deepEqual(types(w, 'AAA', 103, 9, 36), []);
});

test('targets fire once, then stop closes the trade', () => {
  const w = new IntradayWatcher([plan]);
  types(w, 'AAA', 99, 9, 20);
  assert.deepEqual(types(w, 'AAA', 100.4, 9, 40), ['ENTRY']);
  assert.deepEqual(types(w, 'AAA', 104.2, 10, 0), ['TARGET1']);
  assert.deepEqual(types(w, 'AAA', 104.5, 10, 1), []);
  assert.deepEqual(types(w, 'AAA', 97.9, 10, 30), ['STOP']);
  assert.deepEqual(types(w, 'AAA', 90, 10, 31), []);
});

test('a jump straight to target 2 reports both targets', () => {
  const w = new IntradayWatcher([plan]);
  types(w, 'AAA', 99, 9, 20); types(w, 'AAA', 100.4, 9, 40);
  assert.deepEqual(types(w, 'AAA', 106.5, 10, 0), ['TARGET1', 'TARGET2']);
});

test('late entries are refused and open trades get a 15:15 square-off', () => {
  const late = new IntradayWatcher([plan]);
  assert.deepEqual(types(late, 'AAA', 100.4, 14, 45), ['NO_ENTRY_CLOSE']);
  const open = new IntradayWatcher([plan]);
  types(open, 'AAA', 99, 9, 20); types(open, 'AAA', 100.4, 9, 40);
  assert.deepEqual(types(open, 'AAA', 101, 15, 15), ['SQUARE_OFF']);
});

test('unknown tickers and bad prices are ignored', () => {
  const w = new IntradayWatcher([plan]);
  assert.deepEqual(types(w, 'ZZZ', 100, 10, 0), []);
  assert.deepEqual(types(w, 'AAA', 0, 10, 0), []);
});

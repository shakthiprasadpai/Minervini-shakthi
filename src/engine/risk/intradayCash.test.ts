import test from 'node:test';
import assert from 'node:assert/strict';
import { estimateIntradayCharges, sizeIntradayCash } from './intradayCash';

const base = { capital: 100000, riskPercent: 0.5, leverage: 5, entry: 500, stop: 490, target1: 520, target2: 530 };

test('quantity is limited by risk, and all-in loss at the stop stays inside the risk budget', () => {
  const s = sizeIntradayCash(base);
  assert.equal(s.limitedBy, 'risk');
  assert.ok(s.quantity > 0 && s.quantity <= 50);                 // 500 risk / Rs 10 per share
  assert.ok(s.lossAtStop <= 500);
  assert.ok(s.marginRequired <= base.capital);
  assert.ok(s.profitAtTarget2 > s.profitAtTarget1 && s.profitAtTarget1 > 0);
});

test('quantity is limited by margin when the stop is very tight', () => {
  const s = sizeIntradayCash({ ...base, stop: 499.5, leverage: 2 });
  assert.equal(s.limitedBy, 'margin');
  assert.ok(s.quantity <= Math.floor(100000 * 2 / 500));
  assert.ok(s.marginRequired <= 100000);
});

test('bad inputs give zero quantity', () => {
  assert.equal(sizeIntradayCash({ ...base, stop: 510 }).quantity, 0);
  assert.equal(sizeIntradayCash({ ...base, capital: 0 }).quantity, 0);
  assert.equal(sizeIntradayCash({ ...base, leverage: 0.5 }).quantity, 0);
});

test('charges are positive, grow with turnover, and are zero for bad input', () => {
  const small = estimateIntradayCharges(10, 500, 510), big = estimateIntradayCharges(100, 500, 510);
  assert.ok(small > 40 && big > small);                          // two Rs 20 orders plus GST at least
  assert.equal(estimateIntradayCharges(0, 500, 510), 0);
});

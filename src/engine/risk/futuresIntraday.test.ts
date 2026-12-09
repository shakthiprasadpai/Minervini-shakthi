import test from 'node:test';
import assert from 'node:assert/strict';
import { estimateFuturesCharges, sizeFuturesIntraday } from './futuresIntraday';

const base = { capital: 500000, riskPercent: 1, lotSize: 100, marginPercent: 12, entry: 1000, stop: 990, target1: 1020, target2: 1030 };

test('whole lots, risk-limited, loss at stop inside the budget', () => {
  const s = sizeFuturesIntraday(base);
  assert.equal(s.limitedBy, 'risk');
  assert.ok(s.lots >= 1 && s.lots <= 5);                         // 5000 risk / (100 x 10) = 5 lots before charges
  assert.equal(s.quantity, s.lots * 100);
  assert.ok(s.lossAtStop <= 5000);
  assert.ok(s.profitAtTarget2 > s.profitAtTarget1 && s.profitAtTarget1 > 0);
});

test('margin-limited and unaffordable cases', () => {
  assert.equal(sizeFuturesIntraday({ ...base, stop: 999.9, capital: 100000 }).limitedBy, 'margin');
  const none = sizeFuturesIntraday({ ...base, capital: 50000 });  // one lot loses Rs 1000+ of a Rs 500 budget
  assert.equal(none.lots, 0);
});

test('bad inputs and charges', () => {
  assert.equal(sizeFuturesIntraday({ ...base, lotSize: 0 }).lots, 0);
  assert.equal(sizeFuturesIntraday({ ...base, stop: 1010 }).lots, 0);
  assert.ok(estimateFuturesCharges(100, 1000, 1010) > 40);
});

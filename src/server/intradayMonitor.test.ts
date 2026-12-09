import test from 'node:test';
import assert from 'node:assert/strict';
import { describePlan, intradayMonitorEnabled } from './intradayMonitor';

const plan = { ticker: 'TITAN', cap: 'Large', entry: 4846.85, stop: 4741.65, target1: 5057.25, target2: 5162.45 };

test('off without capital; with capital it sizes cash and adds futures only for listed lot sizes', () => {
  delete process.env.INTRADAY_CAPITAL;
  assert.equal(intradayMonitorEnabled(), false);
  process.env.INTRADAY_CAPITAL = '500000'; delete process.env.FNO_LOT_SIZES;
  assert.equal(intradayMonitorEnabled(), true);
  const cashOnly = describePlan(plan);
  assert.match(cashOnly, /Cash \(MIS\): \d+ shares/);
  assert.doesNotMatch(cashOnly, /Futures/);
  process.env.FNO_LOT_SIZES = '{"TITAN":175}';
  assert.match(describePlan(plan), /Futures: (\d+ lot|skip)/);
  process.env.FNO_LOT_SIZES = 'not json';
  assert.doesNotMatch(describePlan(plan), /Futures/);
  delete process.env.INTRADAY_CAPITAL; delete process.env.FNO_LOT_SIZES;
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { autoLoginEnabled, autoLoginMissing, ensureLoggedIn, loginWithTotp, msUntilNextLogin } from './fivePaisaAutoLogin';

test('off by default and lists the missing settings by name', () => {
  delete process.env.FIVEPAISA_AUTO_LOGIN;
  assert.equal(autoLoginEnabled(), false);
  for (const k of ['FIVEPAISA_PIN', 'FIVEPAISA_TOTP_SECRET', 'FIVEPAISA_TOTP_LOGIN_URL']) delete process.env[k];
  assert.ok(autoLoginMissing().includes('FIVEPAISA_TOTP_LOGIN_URL'));
});

test('loginWithTotp sends the TOTP body and surfaces a failure message without secrets', async () => {
  Object.assign(process.env, { FIVEPAISA_APP_KEY: 'AK', FIVEPAISA_LOGIN_ID: 'me@x.com', FIVEPAISA_PIN: '123456', FIVEPAISA_TOTP_SECRET: 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ', FIVEPAISA_TOTP_LOGIN_URL: 'https://example.test/login' });
  let sent: any;
  const bad = (async (_u: any, init: any) => { sent = JSON.parse(init.body); return { ok: true, json: async () => ({ body: { Message: 'Invalid TOTP' } }) }; }) as any;
  await assert.rejects(loginWithTotp(bad, 59_000), (e: any) => /Invalid TOTP/.test(e.message) && !/123456|GEZD/.test(e.message));
  assert.deepEqual(sent, { head: { Key: 'AK' }, body: { Email_ID: 'me@x.com', TOTP: '287082', PIN: '123456' } });
  await assert.rejects(loginWithTotp((async () => ({ ok: false, status: 500 })) as any, 59_000), /HTTP 500/);
});

test('ensureLoggedIn retries then gives up; succeeds when a later try works', async () => {
  let n = 0;
  assert.equal(await ensureLoggedIn(3, 1, async () => { n++; throw new Error('nope'); }), false);
  assert.equal(n, 3);
  let m = 0;
  assert.equal(await ensureLoggedIn(3, 1, async () => { if (++m < 2) throw new Error('once'); }), true);
});

test('next login is a weekday at 08:30 IST', () => {
  delete process.env.FIVEPAISA_AUTO_LOGIN_TIME;
  const sat = Date.UTC(2026, 11, 12, 6, 0);                       // Saturday 11:30 IST
  const t = new Date(sat + msUntilNextLogin(sat) + 19800000);
  assert.equal(t.getUTCDay(), 1);
  assert.equal(t.getUTCHours() * 60 + t.getUTCMinutes(), 8 * 60 + 30);
});

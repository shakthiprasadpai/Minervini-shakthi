// OPTIONAL unattended 5paisa sign-in using your own TOTP secret. Off unless FIVEPAISA_AUTO_LOGIN="true".
//
// Needs in .env (never commit .env): FIVEPAISA_APP_KEY, FIVEPAISA_ENCRYPTION_KEY, FIVEPAISA_USER_ID (already used by
// the manual sign-in), plus FIVEPAISA_LOGIN_ID (email, client code or mobile), FIVEPAISA_PIN, FIVEPAISA_TOTP_SECRET
// and FIVEPAISA_TOTP_LOGIN_URL (copy the TOTP login endpoint from 5paisa's developer docs: it is not in the code on
// purpose, so a wrong guess can never be used silently). Anyone who can read your .env can sign in to your account:
// keep it private, and use 5paisa's own "TOTP" setup so you can revoke it. It only fetches a token; it places no orders.
import { fivePaisaAuth } from './fivePaisaAuthService';
import { totp } from './totp';
import { sendTelegramAlert, telegramAlertsConfigured } from './telegramAlertService';

const env = (k: string) => (process.env[k] || '').trim();

export function autoLoginEnabled(): boolean { return env('FIVEPAISA_AUTO_LOGIN').toLowerCase() === 'true'; }

/** Names of the settings still missing, so the log can say exactly what to add (never the values). */
export function autoLoginMissing(): string[] {
  return ['FIVEPAISA_APP_KEY', 'FIVEPAISA_ENCRYPTION_KEY', 'FIVEPAISA_USER_ID', 'FIVEPAISA_LOGIN_ID', 'FIVEPAISA_PIN', 'FIVEPAISA_TOTP_SECRET', 'FIVEPAISA_TOTP_LOGIN_URL'].filter(k => !env(k));
}

type Fetch = typeof fetch;

/** One TOTP sign-in: login call -> RequestToken -> access token (saved by fivePaisaAuth). Throws with a safe message. */
export async function loginWithTotp(fetchImpl: Fetch = fetch, now: number = Date.now()): Promise<void> {
  const res = await fetchImpl(env('FIVEPAISA_TOTP_LOGIN_URL'), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ head: { Key: env('FIVEPAISA_APP_KEY') }, body: { Email_ID: env('FIVEPAISA_LOGIN_ID'), TOTP: totp(env('FIVEPAISA_TOTP_SECRET'), now), PIN: env('FIVEPAISA_PIN') } })
  });
  if (!res.ok) throw new Error('5paisa TOTP login returned HTTP ' + res.status);
  const json: any = await res.json();
  const body = json?.body || {};
  if (!body.RequestToken) throw new Error('5paisa TOTP login failed: ' + (body.Message || json?.head?.StatusDescription || 'no request token returned'));
  await fivePaisaAuth.exchangeRequestToken(String(body.RequestToken));
}

/** Tries up to 3 times, 35 s apart (a TOTP code can be used only once, so a retry waits for the next code). */
export async function ensureLoggedIn(attempts = 3, waitMs = 35_000, login: () => Promise<void> = () => loginWithTotp()): Promise<boolean> {
  if (fivePaisaAuth.getAccessToken()) return true;
  let last = '';
  for (let i = 1; i <= attempts; i++) {
    try { await login(); console.log('[5paisa-auto-login] Signed in.'); return true; }
    catch (e: any) { last = e?.message || String(e); console.error(`[5paisa-auto-login] Attempt ${i}/${attempts} failed: ${last}`); }
    if (i < attempts) await new Promise(r => setTimeout(r, waitMs));
  }
  if (telegramAlertsConfigured()) await sendTelegramAlert(`<b>5paisa auto-login failed</b>\n${last}\nSign in manually from the dashboard.`);
  return false;
}

const IST = 5 * 60 + 30;
export function msUntilNextLogin(now = Date.now()): number {
  const m = /^(\d{1,2}):(\d{2})$/.exec(env('FIVEPAISA_AUTO_LOGIN_TIME') || '08:30');
  const hour = m ? Math.min(23, +m[1]) : 8, minute = m ? Math.min(59, +m[2]) : 30;
  for (let add = 0; add < 8; add++) {
    const ist = new Date(now + IST * 60000 + add * 86400000);
    const dow = ist.getUTCDay();
    if (dow === 0 || dow === 6) continue;
    const t = Date.UTC(ist.getUTCFullYear(), ist.getUTCMonth(), ist.getUTCDate(), hour, minute) - IST * 60000;
    if (t > now) return t - now;
  }
  return 86_400_000;
}

/**
 * Signs in now if there is no valid token (awaited, so the live feed can start after it), then again every weekday
 * at FIVEPAISA_AUTO_LOGIN_TIME (IST, default 08:30). `onTokenReady` restarts the feed after the daily sign-in.
 */
export async function startFivePaisaAutoLogin(onTokenReady: () => Promise<void> | void): Promise<void> {
  if (!autoLoginEnabled()) return;
  const missing = autoLoginMissing();
  if (missing.length) { console.error('[5paisa-auto-login] Off: add these to .env: ' + missing.join(', ')); return; }
  await ensureLoggedIn();
  const loop = () => setTimeout(async () => {
    try { if (await ensureLoggedIn()) await onTokenReady(); } catch (e) { console.error('[5paisa-auto-login] Failed:', e); }
    loop();
  }, msUntilNextLogin()).unref?.();
  loop();
  console.log('[5paisa-auto-login] Armed.');
}

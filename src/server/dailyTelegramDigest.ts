// Sends today's swing pick and one intraday pick per cap bucket to Telegram and/or email once a day, independent of
// anyone having the app open in a browser (unlike DailyPicksCard's auto-send,
// which only fires while a tab is open).
import type { MinerviniTradeSetup } from '../types';
import { pickIntradayByCap, pickSwing } from '../utils/dailyPicks';
import { sendTelegramAlert, telegramAlertsConfigured } from './telegramAlertService';
import { emailAlertsConfigured, sendEmailAlert } from './emailAlertService';

const IST_OFFSET_MINUTES = 5 * 60 + 30;

// Hour/minute in IST the digest should fire. Override with DAILY_TELEGRAM_DIGEST_TIME="HH:MM" (IST).
function getFireTimeIst(): { hour: number; minute: number } {
  const raw = (process.env.DAILY_TELEGRAM_DIGEST_TIME || '09:00').trim();
  const m = /^(\d{1,2}):(\d{2})$/.exec(raw);
  if (!m) return { hour: 9, minute: 0 };
  return { hour: Math.min(23, parseInt(m[1], 10)), minute: Math.min(59, parseInt(m[2], 10)) };
}

function msUntilNextIstFireTime(): number {
  const { hour, minute } = getFireTimeIst();
  const now = new Date();
  const nowIstMinutes = Math.floor(now.getTime() / 60000) + IST_OFFSET_MINUTES;
  const istNow = new Date(nowIstMinutes * 60000);

  const next = new Date(Date.UTC(istNow.getUTCFullYear(), istNow.getUTCMonth(), istNow.getUTCDate(), hour, minute, 0));
  let nextUtcMs = next.getTime() - IST_OFFSET_MINUTES * 60000;
  if (nextUtcMs <= Date.now()) nextUtcMs += 24 * 60 * 60 * 1000;
  return nextUtcMs - Date.now();
}

const escapeHtml = (s: string) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;');

export function formatDigestMessage(swing: ReturnType<typeof pickSwing>, intraday: ReturnType<typeof pickIntradayByCap>): string {
  const lines: string[] = [`🗓️ <b>Today's picks</b>`];
  const section = (label: string, plan: ReturnType<typeof pickSwing>) => {
    if (!plan) {
      lines.push(`\n<b>${label}</b>: no stock qualifies today.`);
      return;
    }
    lines.push(
      `\n<b>${label}: ${escapeHtml(plan.ticker)}</b>\n` +
      `Buy above ₹${plan.entry.toFixed(2)} · Stop ₹${plan.stop.toFixed(2)}\n` +
      `Target 1 ₹${plan.target1.toFixed(2)} · Target 2 ₹${plan.target2.toFixed(2)}\n` +
      `Risk ${plan.riskPercent.toFixed(1)}% · R:R ${plan.rewardRisk.toFixed(1)}\n` +
      `Holding: ${plan.holdingPeriod}`
    );
  };
  section('Swing pick', swing);
  lines.push('\n<b>Intraday picks</b> (buy only above entry, exit by 15:15)');
  for (const { cap, plan } of intraday) {
    lines.push(plan
      ? `${cap}: <b>${escapeHtml(plan.ticker)}</b> buy ₹${plan.entry.toFixed(2)} · SL ₹${plan.stop.toFixed(2)} · T ₹${plan.target1.toFixed(2)} / ₹${plan.target2.toFixed(2)}`
      : `${cap}: no trade`);
  }
  return lines.join('\n');
}

/**
 * Starts a timer that fires once a day at DAILY_TELEGRAM_DIGEST_TIME (IST, default 09:00),
 * running the given screener and sending the resulting swing and intraday picks to Telegram and/or email.
 * No-ops quietly if neither is configured.
 */
export function startDailyTelegramDigest(
  runScreener: () => Promise<{ results: MinerviniTradeSetup[] }>
): void {
  const fire = async () => {
    try {
      if (!telegramAlertsConfigured() && !emailAlertsConfigured()) {
        console.log('[daily-telegram-digest] Skipped: neither Telegram nor email alerts are set up.');
        return;
      }
      const { results } = await runScreener();
      const swing = pickSwing(results);
      const intraday = pickIntradayByCap(results);
      const message = formatDigestMessage(swing, intraday);
      // Each channel is sent on its own, so a failure in one does not block the other.
      const channels = [
        { name: 'Telegram', on: telegramAlertsConfigured(), send: () => sendTelegramAlert(message) },
        { name: 'email', on: emailAlertsConfigured(), send: () => sendEmailAlert("Today's picks", message) }
      ];
      await Promise.all(channels.filter(c => c.on).map(async c => {
        const r = await c.send();
        if (!r.ok) console.error(`[daily-telegram-digest] ${c.name} send failed:`, r.error);
        else console.log(`[daily-telegram-digest] Sent today's picks by ${c.name}.`);
      }));
    } catch (e) {
      console.error('[daily-telegram-digest] Screener run failed:', e);
    } finally {
      scheduleNext();
    }
  };

  const scheduleNext = () => {
    const delay = msUntilNextIstFireTime();
    const { hour, minute } = getFireTimeIst();
    console.log(`[daily-telegram-digest] Next run at ${hour.toString().padStart(2, '0')}:${minute.toString().padStart(2, '0')} IST (in ${Math.round(delay / 60000)} min).`);
    setTimeout(fire, delay);
  };

  scheduleNext();
}

import test from 'node:test';
import assert from 'node:assert/strict';
import { emailAlertsConfigured, sendEmailAlert, toEmailBodies } from './emailAlertService';

test('email alerts stay off until user, password and recipient are all set', async () => {
  delete process.env.SMTP_USER; delete process.env.SMTP_PASS; delete process.env.EMAIL_ALERTS_TO;
  assert.equal(emailAlertsConfigured(), false);
  assert.deepEqual(await sendEmailAlert('s', 'm'), { ok: false, error: 'EMAIL_ALERTS_NOT_CONFIGURED' });
});

test('toEmailBodies: keeps bold in HTML, strips it from plain text', () => {
  const { html, text } = toEmailBodies('<b>M&amp;M</b>\nbuy');
  assert.equal(html, '<b>M&amp;M</b><br>\nbuy');
  assert.equal(text, 'M&M\nbuy');
});

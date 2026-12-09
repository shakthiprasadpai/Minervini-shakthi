// Emails the daily picks digest over SMTP, alongside Telegram.
//
// Set in .env (for Gmail, SMTP_PASS is an App Password, not your normal password):
//   SMTP_USER=you@gmail.com
//   SMTP_PASS=your-16-character-app-password
//   EMAIL_ALERTS_TO=you@gmail.com        (several addresses can be comma-separated)
//   SMTP_HOST / SMTP_PORT                (default smtp.gmail.com / 465)
import nodemailer from 'nodemailer';

const env = (name: string) => (process.env[name] || '').trim();

export function emailAlertsConfigured(): boolean {
  return Boolean(env('SMTP_USER') && env('SMTP_PASS') && env('EMAIL_ALERTS_TO'));
}

/** Turns a Telegram-style message (<b> tags, newlines) into HTML and plain-text email bodies. */
export function toEmailBodies(message: string): { html: string; text: string } {
  return {
    html: message.replace(/\n/g, '<br>\n'),
    text: message.replace(/<\/?b>/g, '').replace(/&lt;/g, '<').replace(/&amp;/g, '&')
  };
}

export async function sendEmailAlert(subject: string, message: string): Promise<{ ok: boolean; error?: string }> {
  if (!emailAlertsConfigured()) return { ok: false, error: 'EMAIL_ALERTS_NOT_CONFIGURED' };
  const port = Number(env('SMTP_PORT')) || 465;
  try {
    const transport = nodemailer.createTransport({
      host: env('SMTP_HOST') || 'smtp.gmail.com',
      port,
      secure: port === 465,
      requireTLS: port !== 465,
      auth: { user: env('SMTP_USER'), pass: env('SMTP_PASS') }
    });
    await transport.sendMail({ from: env('SMTP_USER'), to: env('EMAIL_ALERTS_TO'), subject, ...toEmailBodies(message) });
    return { ok: true };
  } catch (e: any) {
    return { ok: false, error: e?.message || String(e) };
  }
}

"""Trade alerts to Telegram and e-mail. Everything is optional and configured in .env; with nothing set this does nothing.

  Telegram : TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
  E-mail   : SMTP_HOST, SMTP_PORT (587 = STARTTLS, 465 = SSL), SMTP_USER, SMTP_PASSWORD, EMAIL_TO (comma separated), EMAIL_FROM (optional)
  Switch   : NOTIFY=off turns both off.

Sending runs in a background thread, never blocks or breaks a trade, and never includes passwords or keys.
Test it:  python notifier.py
"""
import json
import os
import smtplib
import ssl
import threading
import urllib.request
from email.message import EmailMessage


def _env(k, default=""):
    return (os.getenv(k) or default).strip()


def _to():
    return _env("EMAIL_TO") or _env("ALERT_EMAIL_TO")  # ALERT_EMAIL_TO is what the Automation page already uses


def channels():
    """Which channels are configured right now."""
    if _env("NOTIFY", "on").lower() in ("0", "off", "no", "false"):
        return []
    out = []
    if _env("TELEGRAM_BOT_TOKEN") and _env("TELEGRAM_CHAT_ID"):
        out.append("telegram")
    if _env("SMTP_HOST") and _to():
        out.append("email")
    return out


def _telegram(text):
    url = "https://api.telegram.org/bot%s/sendMessage" % _env("TELEGRAM_BOT_TOKEN")
    body = json.dumps({"chat_id": _env("TELEGRAM_CHAT_ID"), "text": text[:4000], "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def _email(subject, text):
    msg = EmailMessage()
    msg["Subject"] = subject[:150]
    msg["From"] = _env("EMAIL_FROM") or _env("SMTP_USER") or _to().split(",")[0].strip()
    msg["To"] = ", ".join(a.strip() for a in _to().split(",") if a.strip())
    msg.set_content(text)
    host, port = _env("SMTP_HOST"), int(_env("SMTP_PORT", "587") or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as s:
            if _env("SMTP_USER"):
                s.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            if _env("SMTP_USER"):
                s.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
            s.send_message(msg)


def send_now(subject, text):
    """Send synchronously. Returns {channel: 'ok' or an error text}. Used by the test command and the background sender."""
    res = {}
    for ch in channels():
        try:
            _telegram(subject + "\n" + text) if ch == "telegram" else _email(subject, text)
            res[ch] = "ok"
        except Exception as e:  # never let an alert problem reach the trade
            res[ch] = "%s: %s" % (type(e).__name__, str(e)[:120])
    return res


def notify(subject, text=""):
    """Fire and forget."""
    if not channels():
        return
    threading.Thread(target=send_now, args=(subject, text), daemon=True).start()


if __name__ == "__main__":
    from pathlib import Path

    try:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).with_name(".env"))
    except ImportError:
        pass
    ch = channels()
    if not ch:
        print("Nothing configured. Add the Telegram and/or e-mail settings to .env (see README).")
    else:
        print("Sending a test to:", ", ".join(ch))
        for k, v in send_now("5paisa Trade Desk test", "If you can read this, alerts are working.").items():
            print(" ", k, "->", v)

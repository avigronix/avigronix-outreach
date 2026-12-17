"""Alert emails to the admin (Settings → Alerts, else ALERT_EMAIL in .env), sent through a mailbox's SMTP login:
the mailbox chosen under Settings → Alerts, else the REPLY_* mailbox from .env, else the first active mailbox on
the Mailboxes page that has an SMTP host."""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import Mailbox, get_app_settings
from app.services.crypto import decrypt_secret

log = logging.getLogger("alerts")


def smtp_login() -> tuple[str, str, int, str, str] | None:
    """(from address, host, port, user, password) to send alerts with, or None."""
    try:
        with SessionLocal() as db:
            # The chosen one is used even when it is switched off for reading (e.g. info@ only sends alerts).
            chosen = db.get(Mailbox, get_app_settings(db).alert_mailbox_id or 0)
            if chosen is not None and chosen.smtp_host:
                return chosen.email, chosen.smtp_host, chosen.smtp_port, chosen.login, decrypt_secret(chosen.password_enc)
            if settings.reply_email and settings.reply_smtp_host and settings.reply_password:
                return (settings.reply_email, settings.reply_smtp_host, settings.reply_smtp_port,
                        settings.reply_email, settings.reply_password)
            box = db.scalar(select(Mailbox).where(Mailbox.is_active, Mailbox.smtp_host != "")
                            .order_by(Mailbox.id).limit(1))
            if box is not None:
                return box.email, box.smtp_host, box.smtp_port, box.login, decrypt_secret(box.password_enc)
    except Exception as exc:  # an alert must never raise
        log.error("Alert mailbox could not be loaded: %s", exc)
    return None


def alert_recipients() -> list[str]:
    """Addresses from the Settings page; ALERT_EMAIL in .env when that is empty."""
    try:
        with SessionLocal() as db:
            saved = get_app_settings(db).alert_emails
    except Exception as exc:  # an alert must never raise
        log.error("Alert addresses could not be loaded: %s", exc)
        saved = ""
    return [a.strip() for a in (saved or settings.alert_email).split(",") if a.strip()]


def send_alert(subject: str, body: str) -> bool:
    """Best effort: an alert that can't be sent is logged, never raised."""
    log.warning("ALERT: %s — %s", subject, body)
    recipients = alert_recipients()
    login = smtp_login() if recipients else None
    if login is None:
        log.warning("Alert email not sent: add alert addresses on the Settings page and a mailbox with SMTP "
                    "on the Mailboxes page")
        return False
    from_email, host, port, user, password = login
    msg = EmailMessage()
    msg["From"] = f"Outreach dashboard <{from_email}>"
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"[Outreach] {subject}"
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain=from_email.rsplit("@", 1)[1])
    msg.set_content(body + f"\n\nDashboard: {settings.base_url}")
    try:
        context = ssl.create_default_context()
        if port == 465:
            conn = smtplib.SMTP_SSL(host, 465, timeout=30, context=context)
        else:
            conn = smtplib.SMTP(host, port, timeout=30)
            conn.starttls(context=context)
        with conn:
            conn.login(user, password)
            conn.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as exc:
        log.error("Alert email failed: %s", exc)
        return False

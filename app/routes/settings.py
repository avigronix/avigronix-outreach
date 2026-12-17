from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_role, verify_csrf
from app.config import settings as config
from app.db import get_db
from app.models import AuditLog, Mailbox, User, get_app_settings
from app.services.alerts import alert_recipients, send_alert, smtp_login
from app.services.audit import audit
from app.services.validation import normalize_email
from app.services.backup import local_backups
from app.ui import flash, render

router = APIRouter(prefix="/settings", dependencies=[Depends(verify_csrf)])
managers = require_role("admin", "manager")


@router.get("")
def settings_page(request: Request, db: Session = Depends(get_db), user: User = Depends(managers)):
    is_admin = user.role == "admin"
    # The audit log shows every user's actions, so only the admin sees it (Phase 10: user-based tool).
    logs = db.execute(
        select(AuditLog, User.email)
        .outerjoin(User, User.id == AuditLog.user_id)
        .order_by(AuditLog.id.desc())
        .limit(100)
    ).all() if is_admin else []
    return render(request, "settings.html", s=get_app_settings(db), logs=logs, backups=local_backups(),
                  bucket=config.backup_s3_bucket, is_admin=is_admin, env_alert=config.alert_email,
                  alert_to=alert_recipients(), alert_mailbox=(smtp_login() or ("",))[0] if is_admin else "",
                  smtp_boxes=db.scalars(select(Mailbox).where(Mailbox.smtp_host != "").order_by(Mailbox.email)).all()
                  if is_admin else [])


@router.post("")
def save_settings(
    request: Request,
    company_name: str = Form(...),
    postal_address: str = Form(""),
    cap_day_tz: str = Form(...),
    bounce_pause_pct: float = Form(...),
    complaint_pause_pct: float = Form(...),
    pause_min_sends: int = Form(...),
    domain_daily_max: int = Form(...),
    alert_emails: str | None = Form(None),
    alert_mailbox_id: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(managers),
):
    try:
        ZoneInfo(cap_day_tz.strip())
    except (ZoneInfoNotFoundError, ValueError):
        flash(request, f"Unknown timezone: {cap_day_tz}. Use a name like America/New_York.", "error")
        return RedirectResponse("/settings", status_code=303)
    if not (0 < bounce_pause_pct <= 100 and 0 < complaint_pause_pct <= 100):
        flash(request, "Pause thresholds must be between 0 and 100%.", "error")
        return RedirectResponse("/settings", status_code=303)
    if pause_min_sends < 1 or domain_daily_max < 1:
        flash(request, "Minimum sends and per-domain limit must be at least 1.", "error")
        return RedirectResponse("/settings", status_code=303)

    s = get_app_settings(db)
    if alert_emails is not None and user.role == "admin":  # only the admin decides who gets alerts
        addresses = [a.strip() for a in alert_emails.replace(";", ",").split(",") if a.strip()]
        bad = [a for a in addresses if not normalize_email(a)]
        if bad:
            flash(request, f"Not a valid email: {', '.join(bad)}", "error")
            return RedirectResponse("/settings", status_code=303)
        s.alert_emails = ", ".join(dict.fromkeys(normalize_email(a) for a in addresses))[:500]
    if alert_mailbox_id is not None and user.role == "admin":
        box = db.get(Mailbox, int(alert_mailbox_id)) if alert_mailbox_id.isdigit() else None
        if alert_mailbox_id and (box is None or not box.smtp_host):
            flash(request, "That mailbox has no SMTP host: add it on the Mailboxes page first.", "error")
            return RedirectResponse("/settings", status_code=303)
        s.alert_mailbox_id = box.id if box else None
    s.company_name = company_name.strip()
    s.postal_address = postal_address.strip()
    s.cap_day_tz = cap_day_tz.strip()
    s.bounce_pause_pct = bounce_pause_pct
    s.complaint_pause_pct = complaint_pause_pct
    s.pause_min_sends = pause_min_sends
    s.domain_daily_max = domain_daily_max
    audit(db, request, user, "settings_changed", "settings", 1)
    db.commit()
    flash(request, "Settings saved.")
    return RedirectResponse("/settings", status_code=303)


@router.post("/test-alert")
def test_alert(request: Request, user: User = Depends(require_role("admin"))):
    """Send one alert now, so the admin knows alerts arrive."""
    if send_alert("Test alert", f"{user.name} sent this test from the Settings page. Alerts reach you."):
        flash(request, "Test alert sent to " + ", ".join(alert_recipients()) + ". Check the inbox (and spam).")
    else:
        flash(request, "Test alert not sent: add alert addresses below and a mailbox with an SMTP host on the "
                       "Mailboxes page (then press Test connection there).", "error")
    return RedirectResponse("/settings", status_code=303)

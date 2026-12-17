"""Mailboxes page (admin only): the reply mailboxes the worker reads, set up here instead of REPLY_* in .env,
and which users see the unclaimed replies that arrive in each."""

import imaplib
import smtplib
import socket
import ssl

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import require_role, verify_csrf
from app.config import settings
from app.db import get_db
from app.models import ImapCursor, Mailbox, MailboxUser, User
from app.services.access import assigned_user_ids, set_users
from app.services.audit import audit
from app.services.crypto import decrypt_secret, encrypt_secret
from app.services.validation import normalize_email
from app.ui import flash, form_data, render

router = APIRouter(prefix="/mailboxes", dependencies=[Depends(verify_csrf)])
admin_only = require_role("admin")
TIMEOUT = 20


def get_mailbox(db: Session, mailbox_id: int) -> Mailbox:
    box = db.get(Mailbox, mailbox_id)
    if box is None:
        raise HTTPException(status_code=404, detail="Mailbox not found.")
    return box


def as_port(value, default: int) -> int:
    value = str(value or "").strip()
    return int(value) if value.isdigit() else default


def team(db: Session) -> list[User]:
    """Users who can be given a mailbox (the admin sees every reply anyway)."""
    return db.scalars(select(User).where(User.is_active, User.role != "admin").order_by(User.name)).all()


def picked_users(db: Session, form) -> set[int]:
    allowed = {u.id for u in team(db)}
    return {int(i) for i in form.getlist("user_ids") if str(i).isdigit() and int(i) in allowed}


def apply_form(db: Session, box: Mailbox, form) -> str | None:
    """Copy the form onto the mailbox. Returns an error message, or None."""
    email = normalize_email(str(form.get("email", "")))
    if not email:
        return "Email is not valid."
    clash = db.scalar(select(Mailbox.id).where(Mailbox.email == email, Mailbox.id != box.id))
    if clash:
        return f"{email} is already on this page."
    imap_host = str(form.get("imap_host", "")).strip()
    if not imap_host:
        return "IMAP host is required (Google: imap.gmail.com, Zoho paid: imappro.zoho.in)."
    smtp_port = as_port(form.get("smtp_port"), 465)
    if smtp_port not in (465, 587):
        return "SMTP port must be 465 (SSL) or 587 (STARTTLS)."
    password = str(form.get("password", ""))
    if not password and not box.password_enc:
        return "App password is required (create one in the mail provider's security settings)."
    box.email, box.imap_host, box.imap_port = email, imap_host, as_port(form.get("imap_port"), 993)
    box.smtp_host, box.smtp_port = str(form.get("smtp_host", "")).strip(), smtp_port
    box.username = str(form.get("username", "")).strip()
    if password:
        box.password_enc = encrypt_secret(password)
    return None


def page(request: Request, db: Session, box: Mailbox, is_new: bool, error: str | None = None,
         user_ids: set[int] | None = None, status: int = 200):
    cursor = db.scalar(select(ImapCursor).where(ImapCursor.mailbox == box.email)) if box.email else None
    return render(request, "mailboxes/edit.html", status, b=box, is_new=is_new, error=error, team=team(db),
                  user_ids=user_ids if user_ids is not None else
                  (assigned_user_ids(db, MailboxUser, "mailbox_id", box.id) if box.id else set()),
                  cursor=cursor)


@router.get("")
def list_mailboxes(request: Request, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    boxes = db.scalars(select(Mailbox).order_by(Mailbox.email)).all()
    names = {u.id: u.name for u in db.scalars(select(User))}
    users = {b.id: [names[uid] for uid in sorted(assigned_user_ids(db, MailboxUser, "mailbox_id", b.id))]
             for b in boxes}
    cursors = {c.mailbox: c for c in db.scalars(select(ImapCursor))}
    env_box = settings.reply_email.lower() if settings.reply_email and settings.reply_password else ""
    return render(request, "mailboxes/list.html", boxes=boxes, users=users, cursors=cursors,
                  env_box=env_box if env_box not in {b.email for b in boxes} else "")


@router.get("/new")
def new_mailbox(request: Request, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    draft = Mailbox(email="", imap_host="imap.gmail.com", imap_port=993, smtp_host="smtp.gmail.com",
                    smtp_port=465, username="", password_enc="", is_active=True)
    return page(request, db, draft, True)


@router.post("")
def create_mailbox(request: Request, form=Depends(form_data), db: Session = Depends(get_db),
                   admin: User = Depends(admin_only)):
    box = Mailbox(is_active=True, password_enc="", imap_port=993, smtp_port=465, smtp_host="", username="")
    try:
        problem = apply_form(db, box, form)
    except RuntimeError as exc:  # FERNET_KEY missing
        problem = str(exc)
    if problem:
        return page(request, db, box, True, problem, picked_users(db, form), 400)
    db.add(box)
    db.flush()
    set_users(db, MailboxUser, "mailbox_id", box.id, picked_users(db, form))
    audit(db, request, admin, "mailbox_created", "mailbox", box.id, email=box.email)
    db.commit()
    flash(request, f"Mailbox {box.email} added. Click 'Test connection' to check the login.")
    return RedirectResponse(f"/mailboxes/{box.id}", status_code=303)


@router.get("/{mailbox_id}")
def edit_mailbox(request: Request, mailbox_id: int, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    return page(request, db, get_mailbox(db, mailbox_id), False)


@router.post("/{mailbox_id}")
def save_mailbox(request: Request, mailbox_id: int, form=Depends(form_data), db: Session = Depends(get_db),
                 admin: User = Depends(admin_only)):
    box = get_mailbox(db, mailbox_id)
    try:
        problem = apply_form(db, box, form)
    except RuntimeError as exc:
        problem = str(exc)
    if problem:
        db.rollback()
        return page(request, db, get_mailbox(db, mailbox_id), False, problem, picked_users(db, form), 400)
    user_ids = picked_users(db, form)
    set_users(db, MailboxUser, "mailbox_id", box.id, user_ids)
    audit(db, request, admin, "mailbox_updated", "mailbox", box.id, email=box.email, users=sorted(user_ids))
    db.commit()
    flash(request, "Mailbox saved.")
    return RedirectResponse(f"/mailboxes/{box.id}", status_code=303)


def check_login(box: Mailbox) -> list[tuple[str, bool, str]]:
    """Log in by IMAP (and SMTP when set). Reads nothing and sends nothing."""
    results = []
    try:
        password = decrypt_secret(box.password_enc)
    except RuntimeError as exc:
        return [("Password", False, str(exc))]
    try:
        with imaplib.IMAP4_SSL(box.imap_host, box.imap_port, timeout=TIMEOUT) as imap:
            imap.login(box.login, password)
            results.append(("IMAP (reading replies)", True, f"Logged in to {box.imap_host}"))
    except (imaplib.IMAP4.error, OSError, socket.timeout) as exc:
        results.append(("IMAP (reading replies)", False, f"{box.imap_host}: {exc}"))
    if box.smtp_host:
        try:
            context = ssl.create_default_context()
            if box.smtp_port == 465:
                conn = smtplib.SMTP_SSL(box.smtp_host, 465, timeout=TIMEOUT, context=context)
            else:
                conn = smtplib.SMTP(box.smtp_host, box.smtp_port, timeout=TIMEOUT)
                conn.starttls(context=context)
            with conn:
                conn.login(box.login, password)
            results.append(("SMTP (alert emails)", True, f"Logged in to {box.smtp_host}"))
        except (smtplib.SMTPException, OSError) as exc:
            results.append(("SMTP (alert emails)", False, f"{box.smtp_host}: {exc}"))
    return results


@router.post("/{mailbox_id}/test")
def test_mailbox(request: Request, mailbox_id: int, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    box = get_mailbox(db, mailbox_id)
    results = check_login(box)
    ok = all(r[1] for r in results)
    for label, passed, detail in results:
        flash(request, f"{label}: {'OK' if passed else 'failed'} — {detail}", "ok" if passed else "error")
    if ok:
        flash(request, "The worker reads this mailbox every 3 minutes.")
    return RedirectResponse(f"/mailboxes/{box.id}", status_code=303)


@router.post("/{mailbox_id}/status")
def set_status(request: Request, mailbox_id: int, form=Depends(form_data), db: Session = Depends(get_db),
               admin: User = Depends(admin_only)):
    box = get_mailbox(db, mailbox_id)
    box.is_active = form.get("active") == "1"
    audit(db, request, admin, "mailbox_status_changed", "mailbox", box.id, active=box.is_active)
    db.commit()
    flash(request, f"{box.email} is now {'read every 3 minutes' if box.is_active else 'switched off (not read)'}.")
    return RedirectResponse(f"/mailboxes/{box.id}", status_code=303)

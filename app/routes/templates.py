from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth import require_role, verify_csrf
from app.db import get_db
from app.models import Lead, ReplySnippet, Sender, SequenceStep, Template, User, get_app_settings
from app.services.access import can_edit_template, lead_condition, usable_senders
from app.services.audit import audit
from app.services.crypto import unsubscribe_url
from app.services.providers import SendError, provider_for
from app.services.render import LEAD_FIELDS, SAMPLE_LEAD, compose, field_problems, lead_values, lint, render_content
from app.services.suppression import parse_value
from app.ui import flash, local_links, render

router = APIRouter(prefix="/templates", dependencies=[Depends(verify_csrf)])
managers = require_role("admin", "manager")


def get_template(db: Session, template_id: int) -> Template:
    t = db.get(Template, template_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Template not found.")
    return t


def clean_subjects(*subjects: str) -> list[str]:
    return [" ".join(s.split()) for s in subjects if s and s.strip()][:3]


def preview_lead(db: Session, lead_id: str, user: User):
    """A lead of this user to preview with, else the sample lead."""
    lead = db.scalar(select(Lead).where(Lead.id == int(lead_id), lead_condition(user))) if lead_id.isdigit() else None
    return lead if lead is not None else SAMPLE_LEAD


def editable(t: Template, user: User) -> Template:
    if not can_edit_template(t, user):
        raise HTTPException(status_code=403, detail="Only the person who made this template (or the admin) can change "
                                                    "it. Use Duplicate to make your own copy.")
    return t


def custom_fields(db: Session) -> list[str]:
    """Names of the custom fields imports have stored (leads.custom keys), for the merge-field chips."""
    return sorted(db.scalars(select(func.jsonb_object_keys(Lead.custom)).distinct()))


def build_preview(db: Session, user: User, subjects: list[str], body_text: str, body_html: str, lead_id: str) -> dict:
    s = get_app_settings(db)
    lead = preview_lead(db, lead_id, user)
    sender = next((x for x in usable_senders(db, user) if x.status == "active"), None)
    values = lead_values(lead, sender.from_name if sender else "")
    email = lead.email if isinstance(lead, Lead) else lead["email"]
    previews = [
        render_content(subj, body_text, body_html, values, s.company_name, s.postal_address, unsubscribe_url(email))
        for subj in (subjects or [""])
    ]
    known = set(LEAD_FIELDS) | set(custom_fields(db))
    return {"previews": previews,
            "warnings": field_problems(subjects + [body_text, body_html], known) + lint(subjects, body_text, body_html),
            "missing": sorted({m for p in previews for m in p["missing"]}),
            "no_address": not s.postal_address.strip(), "local_links": local_links()}


def lead_label(lead: Lead) -> str:
    name = " ".join(p for p in (lead.first_name, lead.last_name) if p) or lead.email
    return " · ".join(p for p in (name, lead.company, lead.email if name != lead.email else "") if p)


def lead_choices(db: Session, user: User, q: str = "", selected: str = "") -> list[tuple[int, str]]:
    """The user's leads for the preview picker: the latest 50, or those matching `q`; the selected one is kept."""
    stmt = select(Lead).where(lead_condition(user)).order_by(Lead.id.desc()).limit(50)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Lead.first_name.ilike(like), Lead.last_name.ilike(like), Lead.company.ilike(like),
                              Lead.email.ilike(like)))
    leads = list(db.scalars(stmt))
    if selected.isdigit() and all(l.id != int(selected) for l in leads) and isinstance(
            chosen := preview_lead(db, selected, user), Lead):
        leads.insert(0, chosen)
    return [(l.id, lead_label(l)) for l in leads]


def editor_context(db: Session, user: User, t: Template | None, lead_id: str = "") -> dict:
    subjects = t.subject_variants if t else []
    author = db.get(User, t.created_by) if t and t.created_by else None
    return {
        "t": t,
        "can_edit": t is None or can_edit_template(t, user),
        "author": author.name if author else "admin",
        "subjects": subjects + [""] * (3 - len(subjects)),
        "lead_options": lead_choices(db, user, selected=lead_id),
        "lead_total": db.scalar(select(func.count(Lead.id)).where(lead_condition(user))) or 0,
        "custom_fields": custom_fields(db),
        "senders": usable_senders(db, user),
        "lead_id": lead_id,
        **build_preview(db, user, subjects, t.body_text if t else "", t.body_html if t else "", lead_id),
    }


@router.get("")
def list_templates(request: Request, db: Session = Depends(get_db), user: User = Depends(managers)):
    templates = db.scalars(select(Template).order_by(Template.name)).all()
    snippets = db.scalars(select(ReplySnippet).order_by(ReplySnippet.title)).all()
    authors = {u.id: u.name for u in db.scalars(select(User))}
    return render(request, "templates/list.html", templates=templates, snippets=snippets, authors=authors,
                  editable={t.id for t in templates if can_edit_template(t, user)})


@router.get("/new")
def new_template(request: Request, lead_id: str = "", db: Session = Depends(get_db), user: User = Depends(managers)):
    return render(request, "templates/edit.html", **editor_context(db, user, None, lead_id))


@router.post("")
def create_template(
    request: Request,
    name: str = Form(...),
    subject_a: str = Form(...),
    subject_b: str = Form(""),
    subject_c: str = Form(""),
    body_text: str = Form(""),
    body_html: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(managers),
):
    subjects = clean_subjects(subject_a, subject_b, subject_c)
    if not name.strip() or not subjects:
        flash(request, "Name and at least one subject are required.", "error")
        return RedirectResponse("/templates/new", status_code=303)
    t = Template(name=name.strip(), subject_variants=subjects, body_text=body_text.strip(),
                 body_html=body_html.strip(), created_by=user.id)
    db.add(t)
    db.flush()
    audit(db, request, user, "template_created", "template", t.id, name=t.name)
    db.commit()
    flash(request, "Template saved.")
    return RedirectResponse(f"/templates/{t.id}", status_code=303)


@router.post("/preview")
def live_preview(
    request: Request,
    subject_a: str = Form(""),
    subject_b: str = Form(""),
    subject_c: str = Form(""),
    body_text: str = Form(""),
    body_html: str = Form(""),
    lead_id: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(managers),
):
    """HTMX: re-render the preview panel from the editor's current (unsaved) fields."""
    subjects = clean_subjects(subject_a, subject_b, subject_c)
    return render(request, "templates/_preview.html", **build_preview(db, user, subjects, body_text, body_html, lead_id))


@router.get("/lead-options")
def lead_options(request: Request, q: str = "", lead_id: str = "", db: Session = Depends(get_db),
                 user: User = Depends(managers)):
    """HTMX: the preview picker's options for a search."""
    return render(request, "templates/_lead_options.html", lead_options=lead_choices(db, user, q, lead_id), lead_id=lead_id,
                  searching=bool(q.strip()))


# Ready-made replies. Declared before "/{template_id}" so these paths are not read as a template id.

@router.post("/snippets")
def create_snippet(request: Request, title: str = Form(""), body: str = Form(""), db: Session = Depends(get_db),
                   user: User = Depends(managers)):
    if not title.strip() or not body.strip():
        flash(request, "A ready-made reply needs a title and text.", "error")
        return RedirectResponse("/templates#snippets", status_code=303)
    snippet = ReplySnippet(title=title.strip()[:100], body=body.strip(), created_by=user.id)
    db.add(snippet)
    db.flush()
    audit(db, request, user, "snippet_created", "snippet", snippet.id, title=snippet.title)
    db.commit()
    flash(request, f"Ready-made reply “{snippet.title}” saved.")
    return RedirectResponse("/templates#snippets", status_code=303)


@router.post("/snippets/{snippet_id}/delete")
def delete_snippet(request: Request, snippet_id: int, db: Session = Depends(get_db), user: User = Depends(managers)):
    snippet = db.get(ReplySnippet, snippet_id)
    if snippet is None:
        raise HTTPException(status_code=404, detail="Ready-made reply not found.")
    audit(db, request, user, "snippet_deleted", "snippet", snippet.id, title=snippet.title)
    db.delete(snippet)
    db.commit()
    flash(request, f"Ready-made reply “{snippet.title}” deleted.")
    return RedirectResponse("/templates#snippets", status_code=303)


@router.get("/{template_id}")
def edit_template(request: Request, template_id: int, lead_id: str = "", db: Session = Depends(get_db),
                  user: User = Depends(managers)):
    return render(request, "templates/edit.html", **editor_context(db, user, get_template(db, template_id), lead_id))


@router.post("/{template_id}")
def save_template(
    request: Request,
    template_id: int,
    name: str = Form(...),
    subject_a: str = Form(...),
    subject_b: str = Form(""),
    subject_c: str = Form(""),
    body_text: str = Form(""),
    body_html: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(managers),
):
    t = editable(get_template(db, template_id), user)
    subjects = clean_subjects(subject_a, subject_b, subject_c)
    if not name.strip() or not subjects:
        flash(request, "Name and at least one subject are required.", "error")
        return RedirectResponse(f"/templates/{t.id}", status_code=303)
    t.name, t.subject_variants = name.strip(), subjects
    t.body_text, t.body_html = body_text.strip(), body_html.strip()
    audit(db, request, user, "template_updated", "template", t.id)
    db.commit()
    flash(request, "Template saved. Emails already sent keep their old text.")
    return RedirectResponse(f"/templates/{t.id}", status_code=303)


@router.post("/{template_id}/test")
def send_test(
    request: Request,
    template_id: int,
    sender_id: int = Form(...),
    to_email: str = Form(...),
    lead_id: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(managers),
):
    """Send every subject variant of the saved template to an internal address."""
    t = get_template(db, template_id)
    sender = next((x for x in usable_senders(db, user) if x.id == sender_id), None)
    parsed = parse_value(to_email)
    back = RedirectResponse(f"/templates/{t.id}?lead_id={lead_id}", status_code=303)
    if sender is None or parsed is None or parsed[1] != "email":
        flash(request, "Choose a sender and a valid test address.", "error")
        return back
    s = get_app_settings(db)
    values = lead_values(preview_lead(db, lead_id, user), sender.from_name)
    try:
        for i, subject in enumerate(t.subject_variants):
            msg, _ = compose(sender, parsed[0], subject, t.body_text, t.body_html, values,
                             s.company_name, s.postal_address, unsubscribe_url(parsed[0]))
            provider_for(sender).send(msg)
    except (SendError, RuntimeError) as exc:
        flash(request, f"Test email failed: {exc}", "error")
        return back
    t.test_sent_at = datetime.now(timezone.utc)
    audit(db, request, user, "template_test_sent", "template", t.id, to=parsed[0], sender=sender.from_email)
    db.commit()
    flash(request, f"Sent {len(t.subject_variants)} test email(s), one per subject, to {parsed[0]} from {sender.from_email}.")
    return back


@router.post("/{template_id}/duplicate")
def duplicate_template(request: Request, template_id: int, db: Session = Depends(get_db),
                       user: User = Depends(managers)):
    """A new template with the same subjects and body, so the team can change it without touching the original."""
    t = get_template(db, template_id)
    copy = Template(name=f"Copy of {t.name}"[:200], subject_variants=list(t.subject_variants),
                    body_text=t.body_text, body_html=t.body_html, created_by=user.id)
    db.add(copy)
    db.flush()
    audit(db, request, user, "template_duplicated", "template", copy.id, name=copy.name, source=t.id)
    db.commit()
    flash(request, f"Copied “{t.name}”. Rename and edit the copy below; the original is unchanged.")
    return RedirectResponse(f"/templates/{copy.id}", status_code=303)


@router.post("/{template_id}/delete")
def delete_template(request: Request, template_id: int, db: Session = Depends(get_db), user: User = Depends(managers)):
    t = editable(get_template(db, template_id), user)
    if db.scalar(select(SequenceStep.id).where(SequenceStep.template_id == t.id).limit(1)):
        flash(request, "This template is used in a campaign sequence and can't be deleted.", "error")
        return RedirectResponse(f"/templates/{t.id}", status_code=303)
    audit(db, request, user, "template_deleted", "template", t.id, name=t.name)
    db.delete(t)
    db.commit()
    flash(request, f"Template {t.name} deleted.")
    return RedirectResponse("/templates", status_code=303)

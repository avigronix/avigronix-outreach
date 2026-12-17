"""Who sees what (Phase 10, user-based tool). Every page asks here, so the rules live in one place.

- Admin sees everything.
- Leads: a user sees a lead they own or brought in (created_by). Assigning a lead to a sales person keeps it
  visible to the manager who imported it.
- Imports and campaigns: only the user who made them.
- Senders: a user can put a sender in a campaign only when the admin gave them access to it.
- Replies: replies on the user's leads, replies assigned to them, and unclaimed replies (lead without owner)
  that arrived in a mailbox the admin gave them.
- Templates: everyone sees all of them; only the author (or admin) edits or deletes.
- Suppression list: shared by everyone (an unsubscribe must stop every user's emails).
"""

from sqlalchemy import and_, false, or_, select, true
from sqlalchemy.orm import Session

from app.models import (
    Campaign, Lead, LeadImport, Mailbox, MailboxUser, Reply, Sender, SenderUser, Template, User,
)


def is_admin(user: User) -> bool:
    return user.role == "admin"


# ---------- leads ----------

def own_leads(user_id: int):
    """SQL condition: the lead belongs to this user (owner or creator)."""
    return or_(Lead.owner_id == user_id, Lead.created_by == user_id)


def lead_condition(user: User):
    return true() if is_admin(user) else own_leads(user.id)


def can_see_lead(db: Session, lead: Lead, user: User) -> bool:
    if is_admin(user) or user.id in (lead.owner_id, lead.created_by):
        return True
    # An unclaimed reply on this lead may be in one of the user's mailboxes (the reply links to the lead).
    return lead.owner_id is None and db.scalar(
        select(Reply.id).where(Reply.lead_id == lead.id, Reply.mailbox.in_(mailbox_names(db, user))).limit(1)
    ) is not None


def campaign_lead_condition(campaign: Campaign):
    """Leads a campaign may enroll: its creator's leads, or every lead when an admin (or nobody) made it."""
    if campaign.created_by is None:
        return true()
    creator_is_admin = select(User.id).where(User.id == campaign.created_by, User.role == "admin").exists()
    return or_(creator_is_admin, own_leads(campaign.created_by))


# ---------- imports and campaigns ----------

def import_condition(user: User):
    return true() if is_admin(user) else LeadImport.uploaded_by == user.id


def can_see_import(imp: LeadImport, user: User) -> bool:
    return is_admin(user) or imp.uploaded_by == user.id


def campaign_condition(user: User):
    return true() if is_admin(user) else Campaign.created_by == user.id


def can_see_campaign(campaign: Campaign, user: User) -> bool:
    return is_admin(user) or campaign.created_by == user.id


# ---------- templates ----------

def can_edit_template(template: Template, user: User) -> bool:
    return is_admin(user) or template.created_by == user.id


# ---------- senders and mailboxes ----------

def sender_condition(user: User):
    if is_admin(user):
        return true()
    return Sender.id.in_(select(SenderUser.sender_id).where(SenderUser.user_id == user.id))


def usable_senders(db: Session, user: User) -> list[Sender]:
    """Senders this user may pick for a campaign (not disabled)."""
    return db.scalars(select(Sender).where(Sender.status != "disabled", sender_condition(user))
                      .order_by(Sender.type, Sender.from_email)).all()


def mailbox_names(db: Session, user: User) -> list[str]:
    """Mailboxes (by address, as stored on replies) whose unclaimed replies this user sees: the reply mailboxes
    the admin gave them, plus the SMTP senders they may use (an SMTP sender's own inbox is read too)."""
    boxes = db.scalars(select(Mailbox.email).join(MailboxUser, MailboxUser.mailbox_id == Mailbox.id)
                       .where(MailboxUser.user_id == user.id)).all()
    smtp = db.scalars(select(Sender.from_email).join(SenderUser, SenderUser.sender_id == Sender.id)
                      .where(SenderUser.user_id == user.id, Sender.type == "smtp")).all()
    return [b.lower() for b in [*boxes, *smtp]]


def reply_condition(db: Session, user: User):
    """For a query that already joins Lead on Reply.lead_id."""
    if is_admin(user):
        return true()
    names = mailbox_names(db, user)
    unclaimed_here = and_(Lead.owner_id.is_(None), Reply.assigned_to.is_(None), Reply.mailbox.in_(names)) \
        if names else false()
    return or_(own_leads(user.id), Reply.assigned_to == user.id, unclaimed_here)


# ---------- assigning users (admin pages) ----------

def set_users(db: Session, model, key: str, owner_id: int, user_ids: set[int]) -> None:
    """Replace the users linked to one sender (SenderUser, key 'sender_id') or mailbox (MailboxUser, 'mailbox_id')."""
    current = {row.user_id: row for row in db.scalars(select(model).where(getattr(model, key) == owner_id))}
    for uid, row in current.items():
        if uid not in user_ids:
            db.delete(row)
    for uid in user_ids - set(current):
        db.add(model(**{key: owner_id, "user_id": uid}))


def assigned_user_ids(db: Session, model, key: str, owner_id: int) -> set[int]:
    return set(db.scalars(select(model.user_id).where(getattr(model, key) == owner_id)))

"""Messages to the person who made a DSR request (migration 0066).

WHAT IS SENT
------------
  * acknowledgement      -- on intake: the case reference and the date it is due. Nothing about
                            the person's data, because nobody has been verified yet.
  * verification_code    -- the identity code. When it was emailed it is NOT also shown to the
                            operator: a code an operator can see is a code an operator could use.
  * response             -- the letter, when the case is completed.

All go to identity_service.contact_email: the representative when someone acts for the data
principal, otherwise the principal.

HONEST BY CONSTRUCTION
----------------------
Mail goes through the SAME server the monitoring alerts use (ALERT_SMTP_*). With none configured
nothing is sent and the attempt is recorded as 'not_configured' -- the caller then falls back to
what it did before (showing the code to the operator, marking the letter for delivery by hand).
'sent' is recorded only when the mail server accepted the message. A mail failure never stops a
case: it is recorded and reported, and the case carries on.

DSR_MAIL_ENABLED=false switches DSR email off on its own, and DSR_MAIL_FROM_ADDRESS sends DSR mail
from a different address than the alerts (for example privacy@ rather than alerts@).
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.schemas import case
from app.agents.dsr.services import identity_service
from app.db.models import DsrRequest
from app.db.repositories import dsr_repository
from app.services import audit_service

logger = logging.getLogger(__name__)

SENT, NOT_CONFIGURED, FAILED = "sent", "not_configured", "failed"
KIND_ACK, KIND_CODE, KIND_RESPONSE = "acknowledgement", "verification_code", "response"
AUDIT_NOTIFICATION = "dsr.notification"


class DsrMailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="DSR_MAIL_", extra="ignore")

    enabled: bool = True
    #: The From address for DSR mail. Empty = the alerts' sender (ALERT_FROM_ADDRESS / SMTP user).
    from_address: str | None = None
    #: Where replies go, e.g. the grievance officer's mailbox. Optional.
    reply_to: str | None = None
    #: Email an acknowledgement (reference + due date) when a case is opened. Turn off when a portal
    #: in front of this API already acknowledges requests itself.
    send_acknowledgement: bool = True


def acknowledgement_enabled() -> bool:
    return DsrMailSettings().send_acknowledgement


class MonitoringSettings(BaseSettings):
    """The mail SERVER the monitoring alerts use (ALERT_SMTP_*), read from the same environment.
    Read here directly rather than imported from app.monitoring, which stays independent of the
    agents (tests/monitoring/test_monitoring_structure.py)."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="ALERT_", extra="ignore")

    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = True
    smtp_ssl: bool = False
    smtp_timeout_seconds: int = 20
    from_address: str | None = None

    @property
    def sender(self) -> str | None:
        if self.from_address:
            return self.from_address
        return self.smtp_user if self.smtp_user and "@" in self.smtp_user else None


def get_monitoring_settings() -> MonitoringSettings:
    return MonitoringSettings()


def scrub(text: str, limit: int) -> str:
    """One line, bounded, for a stored failure reason."""
    return " ".join((text or "").split())[:limit]


def _settings() -> tuple[DsrMailSettings, MonitoringSettings]:
    return DsrMailSettings(), get_monitoring_settings()


def mail_problem(dsr: DsrMailSettings, smtp: MonitoringSettings) -> str | None:
    """Why DSR mail cannot be sent right now, or None when it can."""
    if not dsr.enabled:
        return "DSR email is switched off (DSR_MAIL_ENABLED=false)."
    if not smtp.smtp_host:
        return "No mail server is set (ALERT_SMTP_HOST), so no email can be sent."
    if not (dsr.from_address or smtp.sender):
        return "No sender address is set (DSR_MAIL_FROM_ADDRESS or ALERT_FROM_ADDRESS)."
    return None


def _send_blocking(smtp: MonitoringSettings, msg: EmailMessage, recipient: str, sender: str) -> None:
    context = ssl.create_default_context()
    if smtp.smtp_ssl:
        server: smtplib.SMTP = smtplib.SMTP_SSL(smtp.smtp_host, smtp.smtp_port, timeout=smtp.smtp_timeout_seconds, context=context)
    else:
        server = smtplib.SMTP(smtp.smtp_host, smtp.smtp_port, timeout=smtp.smtp_timeout_seconds)
    try:
        if not smtp.smtp_ssl and smtp.smtp_starttls:
            server.starttls(context=context)
        if smtp.smtp_user and smtp.smtp_password:
            server.login(smtp.smtp_user, smtp.smtp_password)
        server.send_message(msg, from_addr=sender, to_addrs=[recipient])
    finally:
        try:
            server.quit()
        except Exception:                                                     # noqa: BLE001
            pass


async def deliver(recipient: str | None, subject: str, body: str) -> tuple[str, str | None]:
    """Send one message. (status, reason). Never raises."""
    if not recipient:
        return NOT_CONFIGURED, "The case has no email address to send to."
    dsr, smtp = _settings()
    problem = mail_problem(dsr, smtp)
    if problem:
        return NOT_CONFIGURED, problem
    sender = dsr.from_address or smtp.sender
    msg = EmailMessage()
    msg["Subject"] = " ".join(subject.split())[:200]
    msg["From"] = sender
    msg["To"] = recipient
    if dsr.reply_to:
        msg["Reply-To"] = dsr.reply_to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    try:
        await asyncio.to_thread(_send_blocking, smtp, msg, recipient, sender)
    except Exception as exc:                                                  # noqa: BLE001
        reason = scrub(f"{type(exc).__name__}: {exc}", 200)
        if smtp.smtp_password:
            reason = reason.replace(smtp.smtp_password, "[hidden]")
        return FAILED, reason
    return SENT, None


# ── The messages ─────────────────────────────────────────────────────────────────

def _signature(org_name: str | None) -> str:
    return f"\n\n-- \n{org_name or 'The data protection team'}\nThis message was sent automatically. Please quote your reference in any reply."


def ack_message(request: DsrRequest, org_name: str | None) -> tuple[str, str]:
    due = request.due_at.date().isoformat() if request.due_at else "the date we will confirm"
    subject = f"We have received your request ({request.reference})"
    body = (
        f"Thank you. We have received your request about your personal data.\n\n"
        f"Your reference: {request.reference}\n"
        f"We will respond by: {due}\n\n"
        "Before we look at or change any personal data, we will check your identity. "
        "We may ask you for a verification code or for proof of identity."
    )
    if identity_service.is_representative(request):
        body += (
            "\n\nAs you are making this request for someone else, we will also ask for proof that "
            "you are entitled to act for them."
        )
    return subject, body + _signature(org_name)


def code_message(request: DsrRequest, code: str, minutes: int, org_name: str | None) -> tuple[str, str]:
    subject = f"Your verification code for request {request.reference}"
    life = f"{minutes // 60} hours" if minutes >= 120 and minutes % 60 == 0 else f"{minutes} minutes"
    body = (
        f"Your verification code is: {code}\n\n"
        f"It can be used once and expires in {life}. Give it only to us, through the "
        "channel where you made your request. We will never ask you for it in any other way.\n\n"
        "If you did not make this request, you can ignore this message."
    )
    return subject, body + _signature(org_name)


def response_message(request: DsrRequest, letter: str, org_name: str | None) -> tuple[str, str]:
    subject = f"Our response to your request ({request.reference})"
    return subject, letter + _signature(org_name)


# ── Send and record ──────────────────────────────────────────────────────────────

async def notify(
    db: AsyncSession,
    request: DsrRequest,
    *,
    kind: str,
    subject: str,
    body: str,
    actor_user_id: uuid.UUID | None = None,
    response_id: uuid.UUID | None = None,
) -> dict:
    """Send one message to the case's contact and record the attempt. Returns what happened, for
    the API: {status, reason, recipient, notification_id}."""
    recipient = identity_service.contact_email(request)
    status, reason = await deliver(recipient, subject, body)
    row = await dsr_repository.record_notification(
        db, org_id=request.org_id, request_id=request.id, kind=kind, channel="email",
        recipient=recipient, subject=subject[:200], response_id=response_id,
        status=status, reason=reason, created_by_user_id=actor_user_id,
    )
    await audit_service.record(
        db, org_id=request.org_id, actor_user_id=actor_user_id, action=AUDIT_NOTIFICATION,
        entity_type=case.AUDIT_ENTITY, entity_id=request.id,
        # The subject and status only: never the body, which may hold a code or the letter.
        after={"kind": kind, "status": status, "reason": reason, "notification_id": str(row.id)},
    )
    if status == FAILED:
        logger.warning("DSR %s %s email was not sent: %s", request.reference, kind, reason)
    return {"status": status, "reason": reason, "recipient": recipient, "notification_id": str(row.id)}


async def organization_name(db: AsyncSession, org_id: uuid.UUID) -> str | None:
    try:
        return await dsr_repository.get_organization_name(db, org_id)
    except Exception:                                                         # noqa: BLE001
        return None


def notification_view(row) -> dict:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "channel": row.channel,
        "recipient": row.recipient,
        "subject": row.subject,
        "status": row.status,
        "reason": row.reason,
        "response_id": str(row.response_id) if row.response_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }

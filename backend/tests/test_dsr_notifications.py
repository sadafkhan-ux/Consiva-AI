"""Messages to the requester (migration 0066).

  * an acknowledgement on intake carries the reference and due date, nothing about their data
  * a verification code is emailed to the contact (the representative when someone acts for the
    principal); when it was emailed the operator is NOT shown it, when it was not they are
  * the response letter is emailed on completion; a failed or impossible send is recorded and
    reported, and never undoes the completion
  * every attempt is recorded honestly, without the code or the letter's text
  * no mail server, or DSR mail switched off, sends nothing and says why

Synthetic data and in-memory fakes only -- the SMTP call itself is replaced.
"""

import pytest

from app.agents.dsr.errors import CaseNotReadyError
from app.agents.dsr.schemas import case
from app.agents.dsr.services import notification_service, representation_service, response_service
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from app.db.repositories import dsr_repository
from tests.test_dsr_end_to_end import NOW, ORG, USER, FakeDB, world  # noqa: F401

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")


@pytest.fixture
def mail_works(world, monkeypatch):
    """A mail server that accepts every message."""
    async def accept(recipient, subject, body):
        world.mail_outbox.append({"to": recipient, "subject": subject, "body": body})
        return "sent", None
    monkeypatch.setattr(notification_service, "deliver", accept)

    async def zero(*a, **k):
        return 0
    monkeypatch.setattr(dsr_repository, "purge_evidence_pushes", zero)
    return world


async def _open(text="Show me my personal data.", **extra):
    out = await dsr_routes.create_request(
        payload=dsr_routes.DsrCreate(raw_request=text, requester_email="p@x.com", **extra),
        user=ADMIN, db=FakeDB(),
    )
    return out


def _request(world, out):
    return next(r for r in world.requests.values() if str(r.id) == out["id"])


# ── Acknowledgement ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_intake_sends_an_acknowledgement_with_the_reference_and_due_date_only(mail_works):
    out = await _open()
    sent = mail_works.mail_outbox[-1]
    assert sent["to"] == "p@x.com"
    assert out["reference"] in sent["subject"] and out["reference"] in sent["body"]
    assert "We will respond by" in sent["body"]
    assert "Test Org" in sent["body"]
    kinds = [(n.kind, n.status) for n in mail_works.notifications]
    assert kinds == [("acknowledgement", "sent")]


@pytest.mark.asyncio
async def test_the_acknowledgement_can_be_switched_off(mail_works, monkeypatch):
    monkeypatch.setenv("DSR_MAIL_SEND_ACKNOWLEDGEMENT", "false")
    await _open()
    assert mail_works.mail_outbox == []


@pytest.mark.asyncio
async def test_a_representative_is_acknowledged_and_told_authority_will_be_checked(mail_works):
    await _open(
        requester_role="guardian", representative_name="Parent", representative_email="parent@x.com",
    )
    sent = mail_works.mail_outbox[-1]
    assert sent["to"] == "parent@x.com"
    assert "entitled to act for them" in sent["body"]


# ── Verification code ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_emailed_code_is_not_shown_to_the_operator(mail_works):
    out = await _open()
    result = await dsr_routes.start_identity_challenge(
        request_id=_request(mail_works, out).id, user=ADMIN, db=FakeDB(),
    )
    assert result["emailed"] is True
    assert result["challenge"] is None
    code_mail = mail_works.mail_outbox[-1]
    assert "Your verification code is:" in code_mail["body"]
    assert "24 hours" in code_mail["body"]
    assert "not shown here" in result["delivery_note"]


@pytest.mark.asyncio
async def test_without_a_mail_server_the_code_is_shown_once_and_the_reason_given(world):
    out = await _open()
    result = await dsr_routes.start_identity_challenge(
        request_id=_request(world, out).id, user=ADMIN, db=FakeDB(),
    )
    assert result["emailed"] is False
    assert result["challenge"]
    assert "ALERT_SMTP_HOST" in result["delivery_note"]
    codes = [n for n in world.notifications if n.kind == "verification_code"]
    assert codes and codes[-1].status == "not_configured"


@pytest.mark.asyncio
async def test_the_code_is_never_written_to_the_record_or_the_audit_trail(mail_works):
    out = await _open()
    request = _request(mail_works, out)
    await dsr_routes.start_identity_challenge(request_id=request.id, user=ADMIN, db=FakeDB())
    code = mail_works.mail_outbox[-1]["body"].split("Your verification code is: ")[1].split()[0]

    for row in mail_works.notifications:
        assert code not in repr(vars(row))
    for entry in mail_works.audit:
        assert code not in repr(entry)


# ── The response letter ──────────────────────────────────────────────────────────

async def _grievance_ready_to_complete(world):
    out = await _open("I have a grievance about how my data was handled")
    request = _request(world, out)
    await representation_service.resolve_by_person(
        FakeDB(), request, reviewer_user_id=USER, note="We stopped the emails that were sent in error.",
    )
    await response_service.build_response(FakeDB(), request)
    return request


@pytest.mark.asyncio
async def test_completing_a_case_emails_the_letter(mail_works):
    request = await _grievance_ready_to_complete(mail_works)
    result = await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())

    assert result["status"] == case.COMPLETED
    assert result["response_delivery"]["status"] == "sent"
    letter = mail_works.mail_outbox[-1]
    assert "Our response to your request" in letter["subject"]
    assert "We stopped the emails" in letter["body"]
    response_rows = [n for n in mail_works.notifications if n.kind == "response"]
    assert response_rows[-1].response_id == mail_works.responses[-1].id


@pytest.mark.asyncio
async def test_a_failed_send_is_reported_and_does_not_undo_the_completion(world, monkeypatch):
    async def bounce(recipient, subject, body):
        return "failed", "SMTPRecipientsRefused: mailbox unavailable"
    monkeypatch.setattr(notification_service, "deliver", bounce)

    async def zero(*a, **k):
        return 0
    monkeypatch.setattr(dsr_repository, "purge_evidence_pushes", zero)

    request = await _grievance_ready_to_complete(world)
    result = await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())

    assert result["status"] == case.COMPLETED
    assert result["response_delivery"]["status"] == "failed"
    assert "mailbox unavailable" in result["response_delivery"]["reason"]


@pytest.mark.asyncio
async def test_a_letter_can_be_sent_again_only_once_the_case_is_closed(mail_works):
    request = await _grievance_ready_to_complete(mail_works)
    with pytest.raises(CaseNotReadyError, match="still open"):
        await dsr_routes.send_response_again(request_id=request.id, user=ADMIN, db=FakeDB())

    await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())
    again = await dsr_routes.send_response_again(request_id=request.id, user=ADMIN, db=FakeDB())
    assert again["status"] == "sent"
    assert len([n for n in mail_works.notifications if n.kind == "response"]) == 2


@pytest.mark.asyncio
async def test_the_case_lists_every_message_and_its_outcome(mail_works):
    out = await _open()
    rows = await dsr_routes.list_case_notifications(
        request_id=_request(mail_works, out).id, user=ADMIN, db=FakeDB(),
    )
    assert [(r["kind"], r["status"], r["recipient"]) for r in rows] == [("acknowledgement", "sent", "p@x.com")]


# ── The sender itself ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_no_mail_server_sends_nothing(monkeypatch):
    monkeypatch.setenv("DSR_MAIL_ENABLED", "true")
    monkeypatch.setattr(
        notification_service, "get_monitoring_settings",
        lambda: notification_service.MonitoringSettings(_env_file=None, smtp_host=None),
    )
    called = []
    monkeypatch.setattr(notification_service, "_send_blocking", lambda *a: called.append(a))
    status, reason = await notification_service.deliver("p@x.com", "s", "b")
    assert status == "not_configured" and "ALERT_SMTP_HOST" in reason
    assert called == []


@pytest.mark.asyncio
async def test_dsr_mail_can_be_switched_off_on_its_own(monkeypatch):
    monkeypatch.setenv("DSR_MAIL_ENABLED", "false")
    status, reason = await notification_service.deliver("p@x.com", "s", "b")
    assert status == "not_configured" and "DSR_MAIL_ENABLED" in reason


@pytest.mark.asyncio
async def test_a_configured_server_is_used_with_the_dsr_sender(monkeypatch):
    monkeypatch.setenv("DSR_MAIL_ENABLED", "true")
    monkeypatch.setenv("DSR_MAIL_FROM_ADDRESS", "privacy@org.example")
    monkeypatch.setenv("DSR_MAIL_REPLY_TO", "grievance@org.example")
    monkeypatch.setattr(
        notification_service, "get_monitoring_settings",
        lambda: notification_service.MonitoringSettings(_env_file=None, smtp_host="smtp.example", from_address="alerts@org.example"),
    )
    sent = []
    monkeypatch.setattr(
        notification_service, "_send_blocking",
        lambda smtp, msg, recipient, sender: sent.append((msg, recipient, sender)),
    )
    status, reason = await notification_service.deliver("p@x.com", "Subject", "Body")
    assert (status, reason) == ("sent", None)
    msg, recipient, sender = sent[0]
    assert recipient == "p@x.com" and sender == "privacy@org.example"
    assert msg["Reply-To"] == "grievance@org.example"


@pytest.mark.asyncio
async def test_a_smtp_error_is_a_failed_send_with_the_password_hidden(monkeypatch):
    monkeypatch.setenv("DSR_MAIL_ENABLED", "true")
    monkeypatch.setattr(
        notification_service, "get_monitoring_settings",
        lambda: notification_service.MonitoringSettings(
            _env_file=None, smtp_host="smtp.example", from_address="a@org.example", smtp_password="hunter2secret",
        ),
    )

    def boom(*a):
        raise OSError("login failed for hunter2secret")
    monkeypatch.setattr(notification_service, "_send_blocking", boom)
    status, reason = await notification_service.deliver("p@x.com", "s", "b")
    assert status == "failed"
    assert "hunter2secret" not in reason


@pytest.mark.asyncio
async def test_no_address_means_nothing_is_sent():
    status, reason = await notification_service.deliver(None, "s", "b")
    assert status == "not_configured" and "no email address" in reason

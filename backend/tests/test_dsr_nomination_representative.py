"""Nomination (DPDP s.14), requests made on someone else's behalf, and grievances a person resolves
(migration 0064).

  * a nomination is classified, registered on a verified request, supersedes the older one, can be
    revoked, and its letter reports it; only the principal (or a child's guardian) may nominate
  * a representative (nominee, guardian, authorised agent) must pass a SECOND gate -- authority --
    before anything about the principal is searched, pushed or disclosed
  * a nominee is only accepted when the principal's active nomination names them
  * a grievance can be resolved by a person's written outcome, which the letter reports

Synthetic data and in-memory fakes only -- no database, no connector, no network.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agents.dsr.errors import AuthorityRequiredError, CaseNotReadyError, IdentityRequiredError
from app.agents.dsr.rules import request_classifier as rc
from app.agents.dsr.schemas import case
from app.agents.dsr.services import (
    case_service,
    identity_service,
    lifecycle,
    representation_service,
    response_service,
)
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from app.db.models import DsrNomination
from app.db.repositories import dsr_repository
from tests.test_dsr_end_to_end import (  # noqa: F401 -- `world` is a pytest fixture
    NOW,
    ORG,
    USER,
    FakeDB,
    _open_case,
    _verify,
    world,
)

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")


@pytest.fixture
def nominations(world, monkeypatch):
    """dsr_nominations, in memory, on top of the shared DSR world."""
    rows: list[DsrNomination] = []

    async def list_active(db, org_id, *, email, phone, reference):
        def names(r):
            return (
                (email and r.principal_email and r.principal_email.lower() == email.lower())
                or (phone and r.principal_phone == phone)
                or (reference and r.principal_reference == reference)
            )
        return [r for r in reversed(rows) if r.org_id == org_id and r.status == "active" and names(r)]

    async def create(db, *, org_id, **fields):
        row = DsrNomination(id=uuid.uuid4(), org_id=org_id, created_at=datetime.now(UTC), **fields)
        rows.append(row)
        return row

    async def for_request(db, request_id, org_id):
        made = [r for r in rows if r.created_from_request_id == request_id]
        if made:
            return made[-1]
        return next((r for r in rows if r.ended_by_request_id == request_id and r.status == "revoked"), None)

    async def list_all(db, org_id, *, email=None, limit=100):
        return [r for r in rows if r.org_id == org_id and (not email or r.principal_email == email)]

    async def zero(*a, **k):
        return 0

    monkeypatch.setattr(dsr_repository, "list_active_nominations", list_active)
    monkeypatch.setattr(dsr_repository, "create_nomination", create)
    monkeypatch.setattr(dsr_repository, "get_nomination_for_request", for_request)
    monkeypatch.setattr(dsr_repository, "list_nominations", list_all)
    monkeypatch.setattr(dsr_repository, "purge_evidence_pushes", zero)
    return rows


async def _open_for(role, text="Show me my personal data.", **rep):
    """A case the principal a@b.com is the subject of, opened by a representative."""
    fields = representation_service.representation_fields(role=role, **rep)
    request, _ = await case_service.create_case(
        FakeDB(), org_id=ORG, raw_request=text, requester_email="a@b.com",
        created_by_user_id=USER, now=NOW, representation=fields,
    )
    await case_service.classify_case(FakeDB(), request, actor_user_id=USER)
    return request


async def _register(request, **kw):
    return await representation_service.record_nomination(
        FakeDB(), request, reviewer_user_id=USER, action="register",
        nominee_name=kw.get("name", "Ravi Kumar"), nominee_email=kw.get("email", "ravi@x.com"),
        nominee_phone=kw.get("phone"), nominee_relationship="brother",
    )


# ── Classification ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "I want to nominate my brother to handle my data",
    "Please change my nominee to my wife",
    "Revoke my nomination",
    "Who can access my data in the event of my death? I want to name my son.",
    "Mere baad mera beta mera data dekh sake",
])
def test_nomination_requests_are_classified_as_nomination(text):
    result = rc.classify(text)
    assert result.request_type == case.NOMINATION, result.evidence


def test_a_nomination_is_never_searched_and_says_why():
    reason = lifecycle.needs_human_triage(case.NOMINATION, 0.95, "deterministic")
    assert reason and "nomination" in reason
    said, next_step = lifecycle.plain_status(case.REVIEW_REQUIRED, None, case.NOMINATION)
    assert "nomination" in said.lower() and "Record the nominee" in next_step


# ── Intake of a representative ───────────────────────────────────────────────────

def test_a_principal_request_needs_no_authority():
    assert representation_service.representation_fields(role=None) == {
        "requester_role": case.ROLE_SELF, "authority_status": case.AUTHORITY_NOT_REQUIRED,
    }


def test_representative_details_without_a_role_are_refused():
    with pytest.raises(CaseNotReadyError, match="requester_role is 'self'"):
        representation_service.representation_fields(role="self", name="Someone")


@pytest.mark.parametrize("rep, message", [
    ({"email": "g@x.com"}, "representative's name"),
    ({"name": "G"}, "email or phone"),
    ({"name": "G", "email": "not-an-email"}, "name@domain.tld"),
])
def test_a_representative_must_be_named_and_reachable(rep, message):
    with pytest.raises(CaseNotReadyError, match=message):
        representation_service.representation_fields(role="guardian", **rep)


def test_an_unknown_role_is_refused():
    with pytest.raises(CaseNotReadyError, match="requester_role"):
        representation_service.representation_fields(role="lawyer", name="L", email="l@x.com")


# ── The authority gate ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_representative_cannot_have_the_principal_searched_before_authority_is_verified(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com", relationship="mother")
    assert request.authority_status == case.AUTHORITY_PENDING
    await _verify(request)                     # the PARENT is who they say they are

    with pytest.raises(AuthorityRequiredError, match="Verify their authority"):
        await identity_service.assert_identity_satisfied(FakeDB(), request)


@pytest.mark.asyncio
async def test_after_authority_is_verified_the_gate_opens(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com")
    await _verify(request)
    await representation_service.decide_authority(
        FakeDB(), request, reviewer_user_id=USER, decision="verified",
        method="birth_certificate", reference="BC-2015-4471", note="Birth certificate names her as mother",
    )

    await identity_service.assert_identity_satisfied(FakeDB(), request)   # no raise
    assert request.authority_status == case.AUTHORITY_VERIFIED
    assert any(a["action"] == case.AUDIT_AUTHORITY_VERIFIED for a in world.audit)


@pytest.mark.asyncio
async def test_proof_that_cannot_establish_the_role_is_refused(world):
    request = await _open_for("authorised_agent", name="Agent", email="agent@x.com")
    with pytest.raises(CaseNotReadyError, match="does not establish it"):
        await representation_service.decide_authority(
            FakeDB(), request, reviewer_user_id=USER, decision="verified",
            method="birth_certificate", reference="BC-1", note="Looked at a birth certificate",
        )
    assert request.authority_status == case.AUTHORITY_PENDING


@pytest.mark.asyncio
async def test_authority_needs_a_reference_and_a_real_note(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com")
    with pytest.raises(CaseNotReadyError, match="at least"):
        await representation_service.decide_authority(
            FakeDB(), request, reviewer_user_id=USER, decision="verified",
            method="birth_certificate", reference="BC-1", note="ok",
        )
    with pytest.raises(CaseNotReadyError, match="Name the document"):
        await representation_service.decide_authority(
            FakeDB(), request, reviewer_user_id=USER, decision="verified",
            method="birth_certificate", reference="", note="Birth certificate checked in person",
        )


@pytest.mark.asyncio
async def test_a_rejected_representative_closes_the_case_and_nothing_is_searched(world):
    request = await _open_for("authorised_agent", name="Agent", email="agent@x.com")
    await _verify(request)
    await representation_service.decide_authority(
        FakeDB(), request, reviewer_user_id=USER, decision="rejected", method=None,
        reference=None, note="The letter was not signed by the data principal",
    )

    assert request.status == case.REJECTED
    assert request.error_code == case.ERR_AUTHORITY_REJECTED
    with pytest.raises(AuthorityRequiredError) as raised:
        await identity_service.assert_identity_satisfied(FakeDB(), request)
    assert raised.value.code == case.ERR_AUTHORITY_REJECTED


@pytest.mark.asyncio
async def test_the_principal_has_no_authority_to_check(world):
    request = await _open_case("Show me my personal data.")
    with pytest.raises(CaseNotReadyError, match="data principal themself"):
        await representation_service.decide_authority(
            FakeDB(), request, reviewer_user_id=USER, decision="verified",
            method="other", reference="x", note="nothing to check here",
        )


@pytest.mark.asyncio
async def test_a_nominee_is_accepted_only_when_the_principals_nomination_names_them(world, nominations):
    # The principal registers Ravi as nominee.
    nom_case = await _open_case("I want to nominate my brother")
    await _verify(nom_case)
    await _register(nom_case, email="ravi@x.com")

    # Someone NOT nominated asks as nominee: refused.
    stranger = await _open_for("nominee", name="Stranger", email="stranger@x.com")
    with pytest.raises(CaseNotReadyError, match="No active nomination"):
        await representation_service.decide_authority(
            FakeDB(), stranger, reviewer_user_id=USER, decision="verified",
            method="death_certificate", reference="DC-1", note="Death certificate seen",
        )

    # Ravi asks as nominee after the principal's death: accepted, and the nomination is cited.
    ravi = await _open_for("nominee", name="Ravi Kumar", email="ravi@x.com")
    await representation_service.decide_authority(
        FakeDB(), ravi, reviewer_user_id=USER, decision="verified",
        method="death_certificate", reference="DC-2026-118", note="Municipal death certificate checked",
    )
    assert ravi.authority_status == case.AUTHORITY_VERIFIED
    verified = [a for a in world.audit if a["action"] == case.AUDIT_AUTHORITY_VERIFIED]
    assert verified[-1]["after"]["nomination_id"] == str(nominations[0].id)


# ── Identity code goes to the representative ─────────────────────────────────────

@pytest.mark.asyncio
async def test_the_verification_code_is_for_the_representative(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com")
    result = await dsr_routes.start_identity_challenge(request_id=request.id, user=ADMIN, db=FakeDB())
    assert result["deliver_to"] == "parent@x.com"
    assert "representative" in result["delivery_note"]


@pytest.mark.asyncio
async def test_the_case_view_shows_who_is_asking(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com", relationship="mother")
    view = await dsr_routes.get_request(request_id=request.id, user=ADMIN, db=FakeDB())
    assert view["requester_role"] == "guardian"
    assert view["representative"]["name"] == "Parent"
    assert view["authority_status"] == "pending"

    own = await dsr_routes.get_request(
        request_id=(await _open_case("Show me my data")).id, user=ADMIN, db=FakeDB(),
    )
    assert own["requester_role"] == "self" and own["representative"] is None
    assert own["authority_status"] == "not_required"


# ── Nomination ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_nomination_needs_a_verified_principal(world, nominations):
    request = await _open_case("I want to nominate my brother")
    with pytest.raises(IdentityRequiredError):
        await _register(request)
    assert nominations == []


@pytest.mark.asyncio
async def test_registering_a_nomination_moves_the_case_to_its_response_and_the_letter_names_the_nominee(
    world, nominations,
):
    request = await _open_case("I want to nominate my brother")
    await _verify(request)
    row = await _register(request)

    assert row.status == case.NOMINATION_ACTIVE and row.principal_email == "a@b.com"
    assert request.status == case.RESPONSE_PENDING

    drafted = await dsr_routes.generate_response(request_id=request.id, user=ADMIN, db=FakeDB())
    assert "recorded Ravi Kumar as your nominee" in drafted["body_text"]
    assert any(f["type"] == "nomination" for f in drafted["grounded_facts"])

    closed = await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())
    assert closed["status"] == case.COMPLETED


@pytest.mark.asyncio
async def test_a_new_nomination_supersedes_the_old_one(world, nominations):
    first = await _open_case("I want to nominate my brother")
    await _verify(first)
    await _register(first, name="Ravi", email="ravi@x.com")
    second = await _open_case("Please change my nominee to my wife")
    await _verify(second)
    await _register(second, name="Sita", email="sita@x.com")

    assert [n.status for n in nominations] == [case.NOMINATION_SUPERSEDED, case.NOMINATION_ACTIVE]
    assert nominations[0].ended_by_request_id == second.id


@pytest.mark.asyncio
async def test_a_nomination_can_be_revoked_and_the_letter_says_so(world, nominations):
    first = await _open_case("I want to nominate my brother")
    await _verify(first)
    await _register(first)
    revoke = await _open_case("Revoke my nomination")
    await _verify(revoke)
    await representation_service.record_nomination(
        FakeDB(), revoke, reviewer_user_id=USER, action="revoke",
    )

    assert nominations[0].status == case.NOMINATION_REVOKED
    drafted = await dsr_routes.generate_response(request_id=revoke.id, user=ADMIN, db=FakeDB())
    assert "We have revoked your nomination" in drafted["body_text"]


@pytest.mark.asyncio
async def test_revoking_when_nothing_is_nominated_is_refused(world, nominations):
    request = await _open_case("Revoke my nomination")
    await _verify(request)
    with pytest.raises(CaseNotReadyError, match="no active nomination"):
        await representation_service.record_nomination(
            FakeDB(), request, reviewer_user_id=USER, action="revoke",
        )


@pytest.mark.asyncio
async def test_a_nominee_cannot_nominate_someone_else(world, nominations):
    request = await _open_for("nominee", text="I want to nominate my cousin", name="N", email="n@x.com")
    with pytest.raises(CaseNotReadyError, match="cannot nominate someone else"):
        await _register(request)


@pytest.mark.asyncio
async def test_the_principal_cannot_nominate_themself(world, nominations):
    request = await _open_case("I want to nominate someone")
    await _verify(request)
    with pytest.raises(CaseNotReadyError, match="cannot nominate themself"):
        await _register(request, email="a@b.com")


@pytest.mark.asyncio
async def test_a_nomination_response_is_refused_until_it_is_recorded(world, nominations):
    request = await _open_case("I want to nominate my brother")
    await _verify(request)
    with pytest.raises(CaseNotReadyError, match="has not been registered or revoked"):
        await response_service.assert_ready_to_draft(FakeDB(), request)


@pytest.mark.asyncio
async def test_nominations_are_listed_through_the_api(world, nominations):
    request = await _open_case("I want to nominate my brother")
    await _verify(request)
    out = await dsr_routes.record_nomination(
        request_id=request.id,
        payload=dsr_routes.NominationIn(action="register", nominee_name="Ravi", nominee_email="ravi@x.com"),
        user=ADMIN, db=FakeDB(),
    )
    assert out["nomination"]["status"] == "active"
    listed = await dsr_routes.list_nominations(email=None, limit=100, user=ADMIN, db=FakeDB())
    assert [n["nominee_name"] for n in listed] == ["Ravi"]


# ── Grievance resolved by a person ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_grievance_is_resolved_by_a_written_outcome_and_the_letter_reports_it(world, nominations):
    request = await _open_case("I have a grievance about how my data was handled")
    assert request.request_type == case.GRIEVANCE

    await representation_service.resolve_by_person(
        FakeDB(), request, reviewer_user_id=USER,
        note="We found the marketing emails were sent in error and have stopped them.",
    )
    assert request.status == case.RESPONSE_PENDING

    drafted = await dsr_routes.generate_response(request_id=request.id, user=ADMIN, db=FakeDB())
    assert "Outcome of our review:" in drafted["body_text"]
    assert "stopped them" in drafted["body_text"]
    assert "Data Protection Board of India" in drafted["body_text"]

    closed = await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())
    assert closed["status"] == case.COMPLETED


@pytest.mark.asyncio
async def test_only_a_grievance_is_resolved_by_a_written_outcome(world):
    request = await _open_case("Delete my personal information.")
    with pytest.raises(CaseNotReadyError, match="resolved by searching"):
        await representation_service.resolve_by_person(
            FakeDB(), request, reviewer_user_id=USER, note="Deleted it by hand somewhere",
        )


# ── The letter to a representative ───────────────────────────────────────────────

def test_a_letter_to_a_representative_says_who_it_is_addressed_to():
    request = SimpleNamespace(
        reference="DSR-X", request_type=case.ACCESS, received_at=NOW,
        requester_role=case.ROLE_GUARDIAN, representative_name="Parent",
    )
    body = response_service._compose(request, [], [], [], [])
    assert "addressed to Parent" in body and "parent or lawful guardian" in body


@pytest.mark.asyncio
async def test_a_letter_is_refused_while_the_representatives_authority_is_unchecked(world):
    request = await _open_for("guardian", name="Parent", email="parent@x.com")
    await _verify(request)
    with pytest.raises(AuthorityRequiredError):
        await response_service.assert_ready_to_draft(FakeDB(), request)

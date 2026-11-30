"""Requests made for someone else, nominations, and cases a person resolves (DPDP s.13, s.14).

THREE THINGS, ONE IDEA
----------------------
Some DSR work is not "search the records and act on them":

  * A REPRESENTATIVE asks for the data principal: a nominee after the principal's death or
    incapacity (s.14), a parent or lawful guardian (a child, or a person with a disability), or an
    authorised agent. Identity verification proves who the representative is. It does not prove
    they may see someone else's data, so a second check -- AUTHORITY -- must pass before anything
    about the principal is searched or disclosed (identity_service.assert_authority_satisfied).

  * A NOMINATION (s.14) names who may act for the principal later. It is a record the
    organisation keeps (dsr_nominations), registered or revoked by a reviewer on the principal's
    verified request. Nothing in the customer's systems is searched for it.

  * A GRIEVANCE (s.13) is read and answered by a person. The person's written outcome
    (resolution_note) is what the response letter reports.

Every decision here is made by a named reviewer, needs a written reason, and is audited.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.errors import CaseNotReadyError
from app.agents.dsr.schemas import case
from app.agents.dsr.services import case_service, identity_service
from app.db.models import DsrNomination, DsrRequest
from app.db.repositories import dsr_repository
from app.services import audit_service

MIN_NOTE_LENGTH = 10
_EMAIL_SHAPE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


# ── Intake ───────────────────────────────────────────────────────────────────────

def representation_fields(
    *,
    role: str | None,
    name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    relationship: str | None = None,
) -> dict:
    """The dsr_requests columns for who is asking. Validated: a representative must be named and
    reachable, because the identity check and the response go to them."""
    role = (role or case.ROLE_SELF).strip().lower()
    if role not in case.REQUESTER_ROLES:
        raise CaseNotReadyError(f"requester_role must be one of {sorted(case.REQUESTER_ROLES)}")
    if role == case.ROLE_SELF:
        if any((name, email, phone, relationship)):
            raise CaseNotReadyError(
                "representative details were given, but requester_role is 'self'. Set the role "
                "(nominee, guardian or authorised_agent) when someone is asking for another person."
            )
        return {"requester_role": case.ROLE_SELF, "authority_status": case.AUTHORITY_NOT_REQUIRED}
    name = (name or "").strip()
    email = (email or "").strip().lower() or None
    phone = (phone or "").strip() or None
    if not name:
        raise CaseNotReadyError("a request made for someone else needs the representative's name")
    if not (email or phone):
        raise CaseNotReadyError(
            "a request made for someone else needs the representative's email or phone, so they "
            "can be verified and answered"
        )
    if email and not _EMAIL_SHAPE.fullmatch(email):
        raise CaseNotReadyError("representative_email must look like name@domain.tld")
    return {
        "requester_role": role,
        "representative_name": name[:200],
        "representative_email": email,
        "representative_phone": phone,
        "representative_relationship": (relationship or "").strip()[:100] or None,
        "authority_status": case.AUTHORITY_PENDING,
    }


# ── Authority ────────────────────────────────────────────────────────────────────

def _same(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.strip().lower() == b.strip().lower())


async def _matching_nomination(db: AsyncSession, request: DsrRequest) -> DsrNomination | None:
    """The principal's active nomination that names THIS representative, if any."""
    for row in await dsr_repository.list_active_nominations(
        db, request.org_id, email=request.requester_email, phone=request.requester_phone,
        reference=request.requester_reference,
    ):
        if _same(row.nominee_email, request.representative_email) or _same(
            row.nominee_phone, request.representative_phone
        ):
            return row
    return None


async def decide_authority(
    db: AsyncSession,
    request: DsrRequest,
    *,
    reviewer_user_id: uuid.UUID,
    decision: str,
    method: str | None,
    reference: str | None,
    note: str,
    now: datetime | None = None,
) -> DsrRequest:
    """A reviewer accepts or rejects a representative's authority to act for the principal.

    Accepting needs proof of a kind that can establish the role (case.AUTHORITY_METHODS_BY_ROLE),
    a reference to it and a written note. A nominee can only be accepted when the principal's
    active nomination names them (s.14 lets only the nominated person act). Rejecting closes the
    case as REJECTED, because nothing more may be done for a person not entitled to ask.
    """
    if not identity_service.is_representative(request):
        raise CaseNotReadyError(
            f"Case {request.reference} was made by the data principal themself; there is no "
            "representative whose authority needs checking."
        )
    if lifecycle_is_terminal(request):
        raise CaseNotReadyError(f"Case {request.reference} is closed ({request.status}).")
    note = (note or "").strip()
    if len(note) < MIN_NOTE_LENGTH:
        raise CaseNotReadyError(f"Describe what was checked in at least {MIN_NOTE_LENGTH} characters.")
    moment = now or datetime.now(UTC)
    role = request.requester_role

    if decision == "rejected":
        request.authority_status = case.AUTHORITY_REJECTED
        request.authority_method = method if method in case.AUTHORITY_METHODS else None
        request.authority_reference = (reference or "").strip()[:200] or None
        request.authority_note = note
        request.authority_verified_by_user_id = reviewer_user_id
        request.authority_verified_at = moment
        await db.flush()
        await audit_service.record(
            db, org_id=request.org_id, actor_user_id=reviewer_user_id,
            action=case.AUDIT_AUTHORITY_REJECTED, entity_type=case.AUDIT_ENTITY, entity_id=request.id,
            after={"role": role, "method": request.authority_method, "note": note},
        )
        await case_service.transition(
            db, request, case.REJECTED, actor_user_id=reviewer_user_id,
            audit_action=case.AUDIT_REJECTED, error_code=case.ERR_AUTHORITY_REJECTED,
            error_detail=f"The {role.replace('_', ' ')}'s authority to act was not accepted: {note[:300]}",
        )
        return request

    if decision != "verified":
        raise CaseNotReadyError("decision must be 'verified' or 'rejected'")
    allowed = case.AUTHORITY_METHODS_BY_ROLE.get(role, frozenset())
    if method not in allowed:
        raise CaseNotReadyError(
            f"A {role.replace('_', ' ')}'s authority is shown by one of {sorted(allowed)}; "
            f"{method!r} does not establish it."
        )
    reference = (reference or "").strip()
    if not reference:
        raise CaseNotReadyError(
            "Name the document that was checked (for example a certificate or order number)."
        )
    nomination = None
    if role == case.ROLE_NOMINEE:
        nomination = await _matching_nomination(db, request)
        if nomination is None:
            raise CaseNotReadyError(
                "No active nomination by this data principal names this person. Only a nominee the "
                "principal registered may act for them (DPDP s.14); check the nominee's email or "
                "phone against the nomination, or reject the request."
            )
    request.authority_status = case.AUTHORITY_VERIFIED
    request.authority_method = method
    request.authority_reference = reference[:200]
    request.authority_note = note
    request.authority_verified_by_user_id = reviewer_user_id
    request.authority_verified_at = moment
    await db.flush()
    await audit_service.record(
        db, org_id=request.org_id, actor_user_id=reviewer_user_id,
        action=case.AUDIT_AUTHORITY_VERIFIED, entity_type=case.AUDIT_ENTITY, entity_id=request.id,
        after={
            "role": role, "method": method, "reference": reference[:200], "note": note,
            "nomination_id": str(nomination.id) if nomination else None,
        },
    )
    return request


def lifecycle_is_terminal(request: DsrRequest) -> bool:
    return request.status in case.TERMINAL_STATUSES


# ── Moving a person-handled case to its response ─────────────────────────────────

async def _to_response_pending(db: AsyncSession, request: DsrRequest, *, actor: uuid.UUID, detail: dict) -> None:
    """Walk a person-handled case to RESPONSE_PENDING through legal transitions only."""
    if request.status == case.RESPONSE_PENDING:
        return
    if request.status == case.IDENTITY_PENDING:
        await case_service.transition(db, request, case.CLASSIFIED, actor_user_id=actor)
    if request.status == case.RECEIVED:
        await case_service.transition(db, request, case.CLASSIFIED, actor_user_id=actor)
    if request.status in (case.CLASSIFIED, case.IDENTITY_VERIFIED):
        await case_service.transition(
            db, request, case.REVIEW_REQUIRED, actor_user_id=actor,
            audit_action=case.AUDIT_REVIEW_REQUESTED,
        )
    if request.status not in (case.REVIEW_REQUIRED, case.ESCALATED):
        raise CaseNotReadyError(
            f"Case {request.reference} is {request.status}; it cannot be resolved by a person from here."
        )
    await case_service.transition(
        db, request, case.RESPONSE_PENDING, actor_user_id=actor,
        audit_action=case.AUDIT_RESOLVED_BY_PERSON, detail=detail,
    )


async def resolve_by_person(
    db: AsyncSession, request: DsrRequest, *, reviewer_user_id: uuid.UUID, note: str,
) -> DsrRequest:
    """Record a person's outcome for a grievance, and move the case on to its response. The note
    is written for the requester: it is quoted in the response letter."""
    if request.request_type not in case.PERSON_RESOLVED_TYPES:
        raise CaseNotReadyError(
            f"Case {request.reference} is a {request.request_type} request. Only "
            f"{sorted(case.PERSON_RESOLVED_TYPES)} cases are resolved by a written outcome; others "
            "are resolved by searching, planning and executing."
        )
    if lifecycle_is_terminal(request):
        raise CaseNotReadyError(f"Case {request.reference} is closed ({request.status}).")
    note = (note or "").strip()
    if len(note) < MIN_NOTE_LENGTH:
        raise CaseNotReadyError(
            f"Write the outcome for the requester in at least {MIN_NOTE_LENGTH} characters."
        )
    request.resolution_note = note[:5000]
    await db.flush()
    await _to_response_pending(db, request, actor=reviewer_user_id, detail={"resolution": "recorded"})
    return request


# ── Nomination (s.14) ────────────────────────────────────────────────────────────

async def record_nomination(
    db: AsyncSession,
    request: DsrRequest,
    *,
    reviewer_user_id: uuid.UUID,
    action: str,
    nominee_name: str | None = None,
    nominee_email: str | None = None,
    nominee_phone: str | None = None,
    nominee_relationship: str | None = None,
    note: str | None = None,
    now: datetime | None = None,
) -> DsrNomination:
    """Register or revoke the principal's nomination, on a verified nomination request.

    Only the principal (or the parent/guardian of a child principal) may nominate; a nominee or an
    agent cannot name someone else. The requester must be identity-verified (and, for a guardian,
    authority-verified) first, because a nomination decides who may later see the principal's data.
    """
    if request.request_type != case.NOMINATION:
        raise CaseNotReadyError(
            f"Case {request.reference} is a {request.request_type} request, not a nomination."
        )
    if lifecycle_is_terminal(request):
        raise CaseNotReadyError(f"Case {request.reference} is closed ({request.status}).")
    if (getattr(request, "requester_role", None) or case.ROLE_SELF) not in (case.ROLE_SELF, case.ROLE_GUARDIAN):
        raise CaseNotReadyError(
            "A nomination can only be made by the data principal (or the parent or guardian of a "
            "child). A nominee or an agent cannot nominate someone else."
        )
    if await dsr_repository.get_nomination_for_request(db, request.id, request.org_id) is not None:
        raise CaseNotReadyError(
            f"Case {request.reference} has already recorded its nomination. Open a new request to change it."
        )
    # Identity (and, for a guardian, authority) -- the same gate a data search passes.
    await identity_service.assert_identity_satisfied(db, request)
    moment = now or datetime.now(UTC)
    active = await dsr_repository.list_active_nominations(
        db, request.org_id, email=request.requester_email, phone=request.requester_phone,
        reference=request.requester_reference,
    )

    if action == "revoke":
        if not active:
            raise CaseNotReadyError(
                "This data principal has no active nomination to revoke."
            )
        for row in active:
            row.status = case.NOMINATION_REVOKED
            row.ended_by_request_id = request.id
            row.ended_at = moment
        await db.flush()
        result = active[0]
        await audit_service.record(
            db, org_id=request.org_id, actor_user_id=reviewer_user_id,
            action=case.AUDIT_NOMINATION_REVOKED, entity_type=case.AUDIT_ENTITY, entity_id=request.id,
            after={"nominations_revoked": [str(r.id) for r in active]},
        )
    elif action == "register":
        name = (nominee_name or "").strip()
        email = (nominee_email or "").strip().lower() or None
        phone = (nominee_phone or "").strip() or None
        if not name:
            raise CaseNotReadyError("A nomination needs the nominee's name.")
        if not (email or phone):
            raise CaseNotReadyError(
                "A nomination needs the nominee's email or phone, so the nominee can be recognised "
                "and verified if they later act for the principal."
            )
        if email and not _EMAIL_SHAPE.fullmatch(email):
            raise CaseNotReadyError("nominee_email must look like name@domain.tld")
        if _same(email, request.requester_email) or _same(phone, request.requester_phone):
            raise CaseNotReadyError("The data principal cannot nominate themself.")
        for row in active:
            row.status = case.NOMINATION_SUPERSEDED
            row.ended_by_request_id = request.id
            row.ended_at = moment
        result = await dsr_repository.create_nomination(
            db,
            org_id=request.org_id,
            principal_email=request.requester_email,
            principal_phone=request.requester_phone,
            principal_reference=request.requester_reference,
            nominee_name=name[:200],
            nominee_email=email,
            nominee_phone=phone,
            nominee_relationship=(nominee_relationship or "").strip()[:100] or None,
            status=case.NOMINATION_ACTIVE,
            created_from_request_id=request.id,
            created_by_user_id=reviewer_user_id,
        )
        await audit_service.record(
            db, org_id=request.org_id, actor_user_id=reviewer_user_id,
            action=case.AUDIT_NOMINATION_REGISTERED, entity_type=case.AUDIT_ENTITY, entity_id=request.id,
            after={
                "nomination_id": str(result.id),
                "superseded": [str(r.id) for r in active],
                # The nominee's contact details stay on the nomination row, not in the audit trail.
                "nominee_identifiers": sorted(k for k, v in (("email", email), ("phone", phone)) if v),
            },
        )
    else:
        raise CaseNotReadyError("action must be 'register' or 'revoke'")

    if (note or "").strip():
        request.resolution_note = note.strip()[:5000]
        await db.flush()
    await _to_response_pending(db, request, actor=reviewer_user_id, detail={"nomination": action})
    return result


def nomination_view(row: DsrNomination) -> dict:
    return {
        "id": str(row.id),
        "status": row.status,
        "principal_email": row.principal_email,
        "principal_phone": row.principal_phone,
        "principal_reference": row.principal_reference,
        "nominee_name": row.nominee_name,
        "nominee_email": row.nominee_email,
        "nominee_phone": row.nominee_phone,
        "nominee_relationship": row.nominee_relationship,
        "created_from_request_id": str(row.created_from_request_id) if row.created_from_request_id else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
    }

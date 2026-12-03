"""Agent 3 (DSR Fulfillment) API.

Every route is authenticated with the signed-in user's own session (core/security.
get_current_user) and is org-scoped by it. There is no separate DSR key, token or credential to
create or pass: whoever can sign in can use DSR, within their own organisation, and the
configuration routes additionally require the administrator role. Nothing here accepts an org_id
from the caller -- it comes from the verified token and nowhere else, which is what closes the
IDOR §37 asks about.

The long-running steps (search, execution) are QUEUED on the existing agent_jobs
queue rather than run inside the request. A DSR search takes as long as the slowest
authorized source; an execution must survive a dropped connection. Both return the
case with its new status, and the UI polls -- it never shows progress the backend
did not report (§33).
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.connectors import authorization
from app.agents.dsr.connectors.factory import (
    SUPPORTED_CONNECTORS,
    build_connector,
    encrypt_credential,
)
from app.agents.dsr.errors import (
    AdminRequiredError,
    CaseNotReadyError,
    DsrError,
    DsrNotFoundError,
    DuplicateActiveCaseError,
    EvidenceTooLargeError,
    IdentityLimitError,
    SourceNotAuthorizedError,
)
from app.agents.dsr.schemas import case as case_vocab
from app.agents.dsr.schemas.evidence_push import EvidencePush
from app.agents.dsr.services import platform_records_service
from app.agents.dsr.services import (
    approval_service,
    case_service,
    evidence_push_service,
    identity_service,
    lifecycle,
    notification_service,
    outcome_service,
    planning_service,
    processing_context_service,
    processor_coordination_service,
    representation_service,
    response_service,
    sla_service,
)
from app.core.security import CurrentUser, get_current_user
from app.db.repositories import dsr_repository, ropa_repository
from app.db.session import get_db
from app.jobs import queue
from app.services import audit_service, dsr_run_service

router = APIRouter(prefix="/api/v1/dsr", tags=["dsr"])

_EMAIL_SHAPE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


# ── Request models ───────────────────────────────────────────────────────────────

class DsrCreate(BaseModel):
    raw_request: str = Field(min_length=1, max_length=5000)
    requester_email: str | None = Field(default=None, max_length=320)
    requester_phone: str | None = Field(default=None, max_length=40)
    requester_reference: str | None = Field(default=None, max_length=200)
    # Optional (migration 0068): the person's name, used to tell their records from someone
    # else's that share an email or phone. Without it, such matches go to a reviewer.
    requester_name: str | None = Field(default=None, max_length=200)
    idempotency_key: str | None = Field(default=None, max_length=200)
    # Opening a second case while one is still open for the same requester is allowed only with a
    # reason, which is written to the audit trail. A case imported with an idempotency_key (the
    # portal, which has its own request ids) is not subject to this: its key already says which
    # request it is.
    duplicate_override_reason: str | None = Field(default=None, max_length=500)
    # Who is asking (migration 0064). Omitted = the data principal themself, exactly as before.
    # The requester_* identifiers above are always the PRINCIPAL's (they are what is searched);
    # the representative_* fields are the person acting for them, who is verified and answered.
    requester_role: str | None = Field(default=None, max_length=40)
    representative_name: str | None = Field(default=None, max_length=200)
    representative_email: str | None = Field(default=None, max_length=320)
    representative_phone: str | None = Field(default=None, max_length=40)
    representative_relationship: str | None = Field(default=None, max_length=100)

    @field_validator("requester_email")
    @classmethod
    def _looks_like_email(cls, value: str | None) -> str | None:
        # The same shape the screens check. "@" alone, "a@", or an address with a space was being
        # saved as the requester, and then could never be matched, challenged or answered.
        if value is not None and value.strip() and not _EMAIL_SHAPE.fullmatch(value.strip()):
            raise ValueError("requester_email must look like name@domain.tld")
        return value

    @field_validator("duplicate_override_reason")
    @classmethod
    def _reason_is_meaningful(cls, value: str | None) -> str | None:
        if value is not None and value.strip() and len(value.strip()) < 5:
            raise ValueError("duplicate_override_reason must say why in at least 5 characters")
        return value


class VerifyIdentity(BaseModel):
    """Either answer a challenge, or record an out-of-band verification."""

    challenge: str | None = Field(default=None, max_length=200)
    manual: bool = False
    evidence_note: str | None = Field(default=None, max_length=1000)
    # Manual verification says HOW and against WHAT: one of identity_service.MANUAL_METHODS, and
    # the document number / account / facts compared. Both are recorded on the audit trail.
    method: str | None = Field(default=None, max_length=40)
    reference: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _manual_needs_a_method_and_reference(self) -> "VerifyIdentity":
        if self.manual:
            if self.method not in identity_service.MANUAL_METHODS:
                raise ValueError(
                    f"manual verification needs a method, one of {sorted(identity_service.MANUAL_METHODS)}"
                )
            if not (self.reference or "").strip():
                raise ValueError("manual verification needs a reference for what was checked")
        return self


class ClassifyRequest(BaseModel):
    override_type: str | None = Field(default=None, max_length=40)


class AuthorityDecision(BaseModel):
    """A reviewer's decision on whether a representative may act for the data principal."""

    decision: str = Field(pattern="^(verified|rejected)$")
    method: str | None = Field(default=None, max_length=40)
    reference: str | None = Field(default=None, max_length=200)
    note: str = Field(min_length=1, max_length=2000)


class ResolveByPerson(BaseModel):
    """A person's outcome for a grievance, written for the requester."""

    note: str = Field(min_length=1, max_length=5000)


class NominationIn(BaseModel):
    """Register (or revoke) the data principal's nominee (DPDP s.14)."""

    action: str = Field(pattern="^(register|revoke)$")
    nominee_name: str | None = Field(default=None, max_length=200)
    nominee_email: str | None = Field(default=None, max_length=320)
    nominee_phone: str | None = Field(default=None, max_length=40)
    nominee_relationship: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=2000)


class SourceAuthorizationIn(BaseModel):
    """A source's DSR authorization, as an administrator configures it.

    Everything here is an allowlist, and every one defaults to empty. A source with no
    authorization -- or one whose lists are empty -- permits nothing, which is the
    behaviour to want if this endpoint is ever called with a half-built body.
    """

    data_source_id: uuid.UUID
    searchable_tables: list[str] = Field(default_factory=list, max_length=500)
    identity_tables: list[str] = Field(default_factory=list, max_length=500)
    identifier_columns: dict[str, dict[str, str]] = Field(default_factory=dict)
    returnable_columns: dict[str, list[str]] = Field(default_factory=dict)
    record_key_columns: dict[str, list[str]] = Field(default_factory=dict)
    erasable_columns: dict[str, list[str]] = Field(default_factory=dict)
    allow_execution: bool = False
    # The NAME of the environment entry holding the write password -- never the
    # password. Validated as a name, and never echoed back in a response.
    write_credential_ref: str | None = Field(default=None, max_length=128)
    # The write password itself, supplied ONCE by an administrator and stored encrypted
    # (migration 0037). Write-only: no response ever carries it, and as a SecretStr it
    # also stays out of a repr or a validation-error echo. Omit it on a later PUT to
    # keep the stored one; set `clear_write_secret` to remove it.
    write_secret: SecretStr | None = Field(default=None, max_length=512)
    clear_write_secret: bool = False

    @field_validator("write_credential_ref")
    @classmethod
    def _looks_like_a_ref(cls, value: str | None) -> str | None:
        if value and not value.replace("_", "").isalnum():
            raise ValueError(
                "write_credential_ref is the NAME of a secret, not the secret itself; "
                "it must look like an environment variable name"
            )
        return value


class RetentionRuleIn(BaseModel):
    """One retention rule. `authority` is mandatory because a block with no attributable
    source is exactly the unattributable legal claim the engine refuses to make."""

    table_name: str = Field(min_length=1, max_length=63)
    date_column: str = Field(min_length=1, max_length=63)
    retention_days: int = Field(gt=0, le=100 * 365)
    authority: str = Field(min_length=3, max_length=200)
    data_source_id: uuid.UUID | None = None
    applies_to_operations: list[str] = Field(default_factory=lambda: ["delete_record"])
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("applies_to_operations")
    @classmethod
    def _known_operations(cls, value: list[str]) -> list[str]:
        unknown = [op for op in value if op not in case_vocab.MUTATING_OPERATIONS]
        if unknown:
            raise ValueError(
                f"a retention rule may only restrict a writing operation; "
                f"{unknown} are not in {sorted(case_vocab.MUTATING_OPERATIONS)}"
            )
        return value


class RecordSelection(BaseModel):
    """One record, and what the requester decided about it."""

    evidence_id: uuid.UUID
    action: str
    # Only meaningful for `correct`. The new value is always supplied explicitly --
    # the agent never infers what someone meant to change.
    corrections: dict | None = None

    @field_validator("action")
    @classmethod
    def _known_action(cls, value: str) -> str:
        if value not in case_vocab.SELECTIONS:
            raise ValueError(f"action must be one of {sorted(case_vocab.SELECTIONS)}")
        return value


class PlanSelections(BaseModel):
    selections: list[RecordSelection] = Field(default_factory=list, max_length=2000)


class Decision(BaseModel):
    decision: str
    reason: str | None = Field(default=None, max_length=2000)
    edited_payload: dict | None = None

    @field_validator("decision")
    @classmethod
    def _known_decision(cls, value: str) -> str:
        if value not in approval_service.DECISIONS:
            raise ValueError(f"decision must be one of {sorted(approval_service.DECISIONS)}")
        return value


# ── Response shaping ─────────────────────────────────────────────────────────────

def _case_response(request, *, identity_status: str | None = None) -> dict:
    """The case as the UI sees it. `allowed_transitions` comes from the same state
    machine the backend enforces, so the UI can grey out what is genuinely
    impossible rather than maintaining its own copy of the rules (§33, §34)."""
    return {
        "id": str(request.id),
        "reference": request.reference,
        "status": request.status,
        # The customer/portal-facing name, projected from `status` (lifecycle.
        # public_status). `status` stays the stored truth; this never drives a
        # transition. `retryable` says whether POST /retry-execution can recover it.
        "public_status": lifecycle.public_status(request.status, request.error_code),
        # Plain words for people who should not have to read a status code: what happened,
        # and what to do about it. Derived from the stored status and error code only.
        "status_message": lifecycle.plain_status(
            request.status, request.error_code, request.request_type
        )[0],
        "next_step": lifecycle.plain_status(
            request.status, request.error_code, request.request_type
        )[1],
        "retryable": lifecycle.failure_is_retryable(request.status, request.error_code),
        "request_type": request.request_type,
        # The DPDP Act provision this type is handled under (None for other/unclassified).
        "legal_basis": case_vocab.LEGAL_BASIS.get(request.request_type),
        "classification_method": request.classification_method,
        "classification_confidence": request.classification_confidence,
        "raw_request": request.raw_request,
        "requester_email": request.requester_email,
        "requester_phone": request.requester_phone,
        "requester_reference": request.requester_reference,
        "requester_name": getattr(request, "requester_name", None),
        "error_code": request.error_code,
        "error_detail": request.error_detail,
        "identity_status": identity_status,
        # Who is asking (migration 0064). 'self' and 'not_required' for every case the principal opened.
        "requester_role": getattr(request, "requester_role", None) or case_vocab.ROLE_SELF,
        "representative": (
            {
                "name": request.representative_name,
                "email": request.representative_email,
                "phone": request.representative_phone,
                "relationship": request.representative_relationship,
            }
            if identity_service.is_representative(request) else None
        ),
        "authority_status": getattr(request, "authority_status", None) or case_vocab.AUTHORITY_NOT_REQUIRED,
        "authority_method": getattr(request, "authority_method", None),
        "resolution_note": getattr(request, "resolution_note", None),
        "allowed_transitions": sorted(lifecycle.allowed_transitions(request.status)),
        "is_terminal": lifecycle.is_terminal(request.status),
        "sla": sla_service.sla_view(request),
        "created_at": request.created_at.isoformat() if request.created_at else None,
        "closed_at": request.closed_at.isoformat() if request.closed_at else None,
    }


async def _case_with_identity(db: AsyncSession, request) -> dict:
    verification = await dsr_repository.get_latest_identity_verification(
        db, request.id, request.org_id
    )
    return _case_response(request, identity_status=identity_service.effective_status(verification))


# ── Cases ────────────────────────────────────────────────────────────────────────

@router.post("/requests", status_code=status.HTTP_201_CREATED)
async def create_request(
    payload: DsrCreate,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    org_id = uuid.UUID(user.org_id)
    audit_extra = None
    email = (payload.requester_email or "").strip().lower()
    if email and not payload.idempotency_key:
        open_cases = await dsr_repository.find_active_requests_by_email(db, org_id, email)
        if open_cases:
            reason = (payload.duplicate_override_reason or "").strip()
            if not reason:
                refs = ", ".join(c.reference for c in open_cases[:3])
                raise DuplicateActiveCaseError(
                    f"An open case already exists for this requester ({refs}). Open that case "
                    "instead, or give a reason for opening another."
                )
            audit_extra = {
                "duplicate_override_reason": reason,
                "duplicate_of": [c.reference for c in open_cases[:5]],
            }
    representation = representation_service.representation_fields(
        role=payload.requester_role,
        name=payload.representative_name,
        email=payload.representative_email,
        phone=payload.representative_phone,
        relationship=payload.representative_relationship,
    )
    request, is_new = await case_service.create_case(
        db,
        org_id=org_id,
        raw_request=payload.raw_request,
        requester_email=payload.requester_email,
        requester_phone=payload.requester_phone,
        requester_reference=payload.requester_reference,
        requester_name=payload.requester_name,
        idempotency_key=payload.idempotency_key,
        created_by_user_id=uuid.UUID(user.user_id),
        audit_extra=audit_extra,
        representation=representation if representation["requester_role"] != case_vocab.ROLE_SELF else None,
    )
    if is_new:
        # Classify immediately: it reads only the requester's own words, so it is not
        # behind the identity gate, and a classified case is one a reviewer can triage.
        # The due date is then set from the type (a grievance gets its own period).
        await case_service.classify_case(
            db, request, actor_user_id=uuid.UUID(user.user_id),
            sla_overrides=await dsr_repository.get_sla_overrides(db, org_id),
        )
        if notification_service.acknowledgement_enabled():
            # The reference and due date only; nothing about the person's data before verification.
            subject, body = notification_service.ack_message(
                request, await notification_service.organization_name(db, org_id),
            )
            await notification_service.notify(
                db, request, kind=notification_service.KIND_ACK, subject=subject, body=body,
                actor_user_id=uuid.UUID(user.user_id),
            )
    await db.commit()
    return await _case_with_identity(db, request)


@router.get("/requests")
async def list_requests(
    status_filter: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    org_id = uuid.UUID(user.org_id)
    rows = await dsr_repository.list_requests(db, org_id, status=status_filter, limit=limit)
    # The same identity status the detail view shows. The list used to leave it null, so one
    # case read "none" in the list and "pending" when opened.
    verifications = await dsr_repository.latest_identity_verifications(db, org_id, [r.id for r in rows])
    return [
        _case_response(r, identity_status=identity_service.effective_status(verifications.get(r.id)))
        for r in rows
    ]


@router.get("/stats")
async def dsr_statistics(
    days: int | None = Query(default=None, ge=1, le=3650),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Totals for the dashboard: open, closed, overdue, due this week, SLA breaches, closed on time
    or late, average days to close, and counts by status and by request type. `days` limits it to
    cases received in the last N days. Counts only -- no requester details."""
    org_id = uuid.UUID(user.org_id)
    since = datetime.now(UTC) - timedelta(days=days) if days else None
    rows = await dsr_repository.case_rows_for_stats(db, org_id, since=since)
    return {**sla_service.statistics(rows), "window_days": days}


# Declared before /requests/{request_id} so "active" is never read as a case id.
@router.get("/requests/active")
async def active_requests_for_requester(
    email: str = Query(min_length=3, max_length=320),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Open cases for one requester email in this organisation, so a screen can point at the
    existing case before another is opened. Read-only; scoped to the caller's organisation."""
    rows = await dsr_repository.find_active_requests_by_email(db, uuid.UUID(user.org_id), email)
    return [
        {
            "id": str(r.id), "reference": r.reference, "status": r.status,
            "request_type": r.request_type,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/requests/{request_id}")
async def get_request(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    return await _case_with_identity(db, request)


@router.post("/requests/{request_id}/classify")
async def classify(
    request_id: uuid.UUID,
    payload: ClassifyRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    await case_service.classify_case(
        db, request, actor_user_id=uuid.UUID(user.user_id), override_type=payload.override_type,
        sla_overrides=await dsr_repository.get_sla_overrides(db, request.org_id),
    )
    await db.commit()
    return await _case_with_identity(db, request)


# ── Identity verification ────────────────────────────────────────────────────────

@router.post("/requests/{request_id}/identity/challenge")
async def start_identity_challenge(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Issue an email challenge.

    The plaintext challenge is returned ONCE, to the authenticated operator, for
    delivery to the requester -- no outbound email provider is configured in this
    project, so pretending it was sent would be a lie. It is stored only as a hash
    and cannot be recovered afterwards.
    """
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    try:
        verification, challenge = await identity_service.start_challenge(db, request)
    except IdentityLimitError as exc:
        # A refusal is itself evidence: someone keeps asking for codes on a case that is locked
        # out or over its allowance. Written and committed before the error goes back, so the
        # case history shows it rather than the request vanishing in a rollback.
        await audit_service.record(
            db, org_id=request.org_id, actor_user_id=uuid.UUID(user.user_id),
            action=case_vocab.AUDIT_IDENTITY_CHALLENGE_REFUSED, entity_type=case_vocab.AUDIT_ENTITY,
            entity_id=request.id, after={"reason": str(exc)},
        )
        await db.commit()
        raise
    if request.status == case_vocab.RECEIVED:
        await case_service.transition(
            db, request, case_vocab.IDENTITY_PENDING,
            actor_user_id=uuid.UUID(user.user_id),
            audit_action=case_vocab.AUDIT_IDENTITY_STARTED,
        )
    await audit_service.record(
        db, org_id=request.org_id, actor_user_id=uuid.UUID(user.user_id),
        action=case_vocab.AUDIT_IDENTITY_STARTED, entity_type=case_vocab.AUDIT_ENTITY,
        entity_id=request.id,
        after={"method": "email_challenge", "expires_at": verification.expires_at.isoformat()},
    )
    # Email the code to the requester (or representative). When the mail server accepts it, the
    # operator is NOT shown the code: a code an operator can read is one an operator could use.
    # With no mail server, or a failed send, the code is shown once to the operator as before.
    subject, body = notification_service.code_message(
        request, challenge, int(identity_service.CHALLENGE_TTL.total_seconds() // 60),
        await notification_service.organization_name(db, request.org_id),
    )
    delivery = await notification_service.notify(
        db, request, kind=notification_service.KIND_CODE, subject=subject, body=body,
        actor_user_id=uuid.UUID(user.user_id),
    )
    emailed = delivery["status"] == notification_service.SENT
    who = "representative" if identity_service.is_representative(request) else "requester"
    await db.commit()
    return {
        "verification_id": str(verification.id),
        "status": verification.status,
        "expires_at": verification.expires_at.isoformat(),
        "challenge": None if emailed else challenge,
        "max_attempts": verification.max_attempts,
        "emailed": emailed,
        # Who the code is for: the representative when someone is acting for the principal.
        "deliver_to": identity_service.contact_email(request),
        "delivery_note": (
            f"The code was emailed to the {who} at {delivery['recipient']}. It is not shown here."
            if emailed else
            f"No email was sent ({delivery['reason']}). Give this code to the {who} yourself; "
            "it is stored only as a hash and cannot be shown again."
        ),
    }


@router.post("/requests/{request_id}/identity/verify")
async def verify_identity(
    request_id: uuid.UUID,
    payload: VerifyIdentity,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))

    if payload.manual:
        verification = await identity_service.verify_manually(
            db, request,
            reviewer_user_id=uuid.UUID(user.user_id),
            evidence_note=payload.evidence_note or "",
            method=payload.method,
            reference=payload.reference,
        )
    elif payload.challenge:
        verification = await identity_service.submit_challenge(db, request, payload.challenge)
    else:
        raise CaseNotReadyError("supply either a challenge or manual=true with an evidence note")

    satisfied = identity_service.is_satisfied(verification)
    if satisfied and request.status in (case_vocab.RECEIVED, case_vocab.IDENTITY_PENDING, case_vocab.CLASSIFIED):
        await case_service.transition(
            db, request, case_vocab.IDENTITY_VERIFIED,
            actor_user_id=uuid.UUID(user.user_id),
            audit_action=case_vocab.AUDIT_IDENTITY_VERIFIED,
        )
    await db.commit()
    is_challenge = verification.method == "email_challenge"
    return {
        "status": identity_service.effective_status(verification),
        "satisfied": satisfied,
        "attempts": verification.attempts,
        "max_attempts": verification.max_attempts if is_challenge else None,
        "attempts_remaining": (
            max(verification.max_attempts - verification.attempts, 0) if is_challenge else None
        ),
        "case": await _case_with_identity(db, request),
    }


# ── Representatives, grievances and nominations (DPDP s.13, s.14; migration 0064) ──

@router.post("/requests/{request_id}/authority")
async def decide_authority(
    request_id: uuid.UUID,
    payload: AuthorityDecision,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Accept or reject a representative's authority to act for the data principal. Until it is
    accepted nothing about the principal is searched, pushed or disclosed; a rejection closes the
    case as REJECTED."""
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    await representation_service.decide_authority(
        db, request, reviewer_user_id=uuid.UUID(user.user_id), decision=payload.decision,
        method=payload.method, reference=payload.reference, note=payload.note,
    )
    await db.commit()
    return await _case_with_identity(db, request)


@router.post("/requests/{request_id}/resolve")
async def resolve_case_by_person(
    request_id: uuid.UUID,
    payload: ResolveByPerson,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Record a person's outcome for a grievance (written for the requester, quoted in the
    response) and move the case on to its response."""
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    await representation_service.resolve_by_person(
        db, request, reviewer_user_id=uuid.UUID(user.user_id), note=payload.note,
    )
    await db.commit()
    return await _case_with_identity(db, request)


@router.post("/requests/{request_id}/nomination", status_code=status.HTTP_201_CREATED)
async def record_nomination(
    request_id: uuid.UUID,
    payload: NominationIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Register or revoke the data principal's nominee (DPDP s.14) on a verified nomination request,
    then move the case on to its response."""
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    row = await representation_service.record_nomination(
        db, request, reviewer_user_id=uuid.UUID(user.user_id), action=payload.action,
        nominee_name=payload.nominee_name, nominee_email=payload.nominee_email,
        nominee_phone=payload.nominee_phone, nominee_relationship=payload.nominee_relationship,
        note=payload.note,
    )
    await db.commit()
    return {
        "nomination": representation_service.nomination_view(row),
        "case": await _case_with_identity(db, request),
    }


@router.get("/requests/{request_id}/nomination")
async def get_case_nomination(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict | None:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    row = await dsr_repository.get_nomination_for_request(db, request.id, org_id)
    return representation_service.nomination_view(row) if row else None


@router.get("/nominations")
async def list_nominations(
    email: str | None = Query(default=None, max_length=320),
    limit: int = Query(default=100, ge=1, le=500),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """The organisation's nominations (active and historical), optionally for one principal email."""
    rows = await dsr_repository.list_nominations(db, uuid.UUID(user.org_id), email=email, limit=limit)
    return [representation_service.nomination_view(r) for r in rows]


# ── Search ───────────────────────────────────────────────────────────────────────

@router.post("/requests/{request_id}/search")
async def start_search(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Queue the subject search.

    The identity gate is checked HERE as well as inside the search itself, so an
    unverified case is refused at the API boundary rather than queueing a job that
    will only fail once a worker picks it up.
    """
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    await identity_service.assert_identity_satisfied(db, request)

    # A grievance, or a request the classifier could not place, is read by a person
    # before anything is searched. It is routed to review rather than failed, and it
    # leaves the same way any reviewed case does: a person sets the type, then searches.
    triage_reason = lifecycle.needs_human_triage(
        request.request_type, request.classification_confidence, request.classification_method,
    )
    if triage_reason:
        if request.status != case_vocab.REVIEW_REQUIRED:
            await case_service.transition(
                db, request, case_vocab.REVIEW_REQUIRED,
                actor_user_id=uuid.UUID(user.user_id),
                audit_action=case_vocab.AUDIT_REVIEW_REQUESTED,
                error_detail=triage_reason,
            )
        await db.commit()
        return {
            "job_id": None, "triaged": True, "reason": triage_reason,
            "case": await _case_with_identity(db, request),
        }

    # Refuse up front, and leave the case exactly where it is, when there is nothing to
    # search. Queueing the job instead produced a FAILED case that looked broken when the
    # real state was "an administrator has not connected a source yet".
    enabled_sources = [
        a for a in await dsr_repository.list_source_authorizations(db, request.org_id)
        if getattr(a, "enabled", True)
    ]
    if not enabled_sources:
        raise SourceNotAuthorizedError(
            "No data source is connected for DSR. An administrator needs to connect one "
            "under DSR \u2192 Configuration. This request was left unchanged."
        )

    await case_service.transition(
        db, request, case_vocab.SEARCHING,
        actor_user_id=uuid.UUID(user.user_id),
        audit_action=case_vocab.AUDIT_SEARCH_STARTED,
    )
    job = await queue.enqueue(
        db, org_id=request.org_id, job_type="dsr_search",
        payload={"request_id": str(request.id), "org_id": str(request.org_id)},
    )
    await db.commit()
    return {"job_id": str(job.id), "case": await _case_with_identity(db, request)}


@router.get("/requests/{request_id}/results")
async def list_results(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    runs = await dsr_repository.list_search_runs(db, request.id, org_id)
    evidence = await dsr_repository.list_evidence(db, request.id, org_id)
    return {
        "case_status": request.status,
        "case_error_code": request.error_code,
        # Evidence is what a SEARCH found. It says nothing about whether any action on
        # it succeeded, and it stays listed on a failed case -- so say so explicitly
        # rather than letting visible data read as "this worked".
        "evidence_notice": (
            "Records below were found by search. The case itself did not complete "
            f"({request.error_code or 'failed'}); no action on them is confirmed."
            if request.status == case_vocab.FAILED and evidence else None
        ),
        "search_runs": [
            {
                "id": str(r.id), "source": r.source_name, "status": r.status,
                "matches": r.match_count, "distinct_subjects": r.distinct_subject_count,
                # Same defensive coalesce response_service.py's _collect_facts already
                # applies to this same column, for the same reason: a NOT NULL default
                # at the schema level doesn't protect a row written before that
                # constraint existed, or left mid-write by a source search that raised.
                "tables_searched": list(r.tables_searched or []), "error_code": r.error_code,
                "error_detail": r.error_detail,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            }
            for r in runs
        ],
        "evidence": [
            {
                "id": str(e.id), "search_run_id": str(e.search_run_id) if e.search_run_id else None,
                "source": e.source_name, "table": e.table_name,
                "matched_column": e.matched_column, "identifier_kind": e.identifier_kind,
                "match_type": e.match_type, "confidence": e.confidence,
                "record_reference": e.record_reference, "record_snapshot": e.record_snapshot or {},
                # Agent 2's data category for the column that matched, so a reviewer
                # reads "Contact Data" rather than having to know what `customer_email`
                # signifies. Null where the classifier could not place the column.
                "ropa_category": e.ropa_category,
                "observed_at": e.observed_at.isoformat() if e.observed_at else None,
            }
            for e in evidence
        ],
    }


# ── Push evidence: Consiva runs the lookup itself and posts back the result ─────
#
# The pull path above (`POST /search`) has the agent connect to the customer's
# database itself. An org with no registered source (no `ropa_data_sources` row,
# and therefore nothing `/config/sources` could ever authorize) can never use
# it -- every case ends in `failed`/SOURCE_NOT_AUTHORIZED. Consiva already holds
# those credentials; this lets it run the search and hand the agent the matched
# records instead, following the same push shape ROPA's `/evidence` already uses
# (app/api/v1/routes/ropa.py's `ingest_evidence`) -- same auth as every other DSR route (the
# signed-in user's session; a system pushing evidence signs in as a user, it does not carry a
# separate key), same idempotency contract (a retried push with the same key returns what the
# first one produced).

@router.post("/requests/{request_id}/evidence", status_code=status.HTTP_201_CREATED)
async def push_evidence(
    request_id: uuid.UUID,
    http_request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Accept evidence Consiva's own lookup produced, analyze it, and leave the
    case in the SAME state a pull search would reach: classified, evidenced,
    planned (constraints and retention applied), and -- for an ambiguous or
    truncated result -- routed to REVIEW_REQUIRED exactly as an ambiguous
    connector-driven search already is.

    Refused with 409 unless the case's identity is verified (the same gate
    `/search` applies) and the case is in a status that may legally move to
    SEARCHING -- `failed` included, so a case stuck there by
    SOURCE_NOT_AUTHORIZED can be recovered this way. Refused with 413, the limit
    named in the message, over a documented ceiling on tables, rows per table,
    total rows, or payload bytes -- never silently truncated, which would hand
    the plan builder an incomplete answer it believes is complete.

    The payload bytes are checked on the RAW body, before it is parsed at all, so
    an oversized push is refused without ever being held in parsed form; see
    evidence_push_service.MAX_PUSH_PAYLOAD_BYTES.
    """
    raw = await http_request.body()
    if len(raw) > evidence_push_service.MAX_PUSH_PAYLOAD_BYTES:
        raise EvidenceTooLargeError(
            f"push payload is {len(raw)} byte(s); max "
            f"{evidence_push_service.MAX_PUSH_PAYLOAD_BYTES} bytes"
        )
    try:
        push = EvidencePush.model_validate_json(raw)
    except ValidationError as exc:
        # The same 422 envelope every other malformed body on this API gets
        # (app/main.py's RequestValidationError handler) -- "too large" (413,
        # above) and "malformed" are different outcomes and must not share a code.
        raise RequestValidationError(exc.errors()) from exc

    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    run, plan, _actions = await dsr_run_service.ingest_pushed_evidence(
        db, request, push,
        actor_user_id=uuid.UUID(user.user_id),
    )
    await db.commit()
    return {
        "search_run_id": str(run.id),
        "evidence_count": run.match_count,
        "case": await _case_with_identity(db, request),
        "plan": (await _plan_response(db, request, org_id)) if plan is not None else None,
    }


# Several sources searched at once (Consiva's integration hub, 2026-11-30). Bounded: the number of
# sources, and the raw body at that many single pushes' worth of bytes.
MAX_SOURCES_PER_BATCH = 50


class EvidenceBatch(BaseModel):
    pushes: list[EvidencePush] = Field(min_length=1, max_length=MAX_SOURCES_PER_BATCH)


@router.post("/requests/{request_id}/evidence/batch", status_code=status.HTTP_201_CREATED)
async def push_evidence_batch(
    request_id: uuid.UUID,
    http_request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Evidence from several sources for one case, in one call: one search run per source and
    ONE plan built with every source's grant (one push per call would plan each call with only
    its own source). The same gates as /evidence, checked for every source before anything is
    stored. Each push's limits are its own."""
    raw = await http_request.body()
    ceiling = evidence_push_service.MAX_PUSH_PAYLOAD_BYTES * MAX_SOURCES_PER_BATCH
    if len(raw) > ceiling:
        raise EvidenceTooLargeError(f"batch payload is {len(raw)} byte(s); max {ceiling} bytes")
    try:
        batch = EvidenceBatch.model_validate_json(raw)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc

    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    runs, plan, _actions = await dsr_run_service.ingest_pushed_batch(
        db, request, batch.pushes, actor_user_id=uuid.UUID(user.user_id),
    )
    await db.commit()
    return {
        "search_run_ids": [str(r.id) for r in runs],
        "evidence_count": sum(r.match_count or 0 for r in runs),
        "case": await _case_with_identity(db, request),
        "plan": (await _plan_response(db, request, org_id)) if plan is not None else None,
    }


class ExecutionReportItem(BaseModel):
    """What Consiva actually carried out for ONE manifest action."""

    action_id: uuid.UUID
    status: str
    rows_affected: int | None = Field(default=None, ge=0)
    occurred_at: datetime | None = None
    error_text: str | None = Field(default=None, max_length=2000)

    @field_validator("status")
    @classmethod
    def _known_status(cls, value: str) -> str:
        if value not in ("done", "failed", "skipped"):
            raise ValueError("status must be one of 'done', 'failed', 'skipped'")
        return value


class ExecutionReport(BaseModel):
    items: list[ExecutionReportItem] = Field(min_length=1, max_length=2000)


@router.post("/requests/{request_id}/execution-report")
async def execution_report(
    request_id: uuid.UUID,
    payload: ExecutionReport,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Consiva reports what it actually did with the execution manifest
    `POST /execute` handed back: per action id, whether it was done/failed/skipped,
    how many rows it affected, when, and why if it failed.

    Idempotent per action id -- reporting the same action twice returns the first
    recorded outcome rather than double-counting it. Once every manifest action has
    a reported outcome, the case closes the same way a connector-driven execution
    already does: EXECUTION_VERIFIED (or FAILED if nothing succeeded), then
    RESPONSE_PENDING, so `/response` and `/complete` need no change at all --
    `/complete` already closes a case COMPLETED or PARTIALLY_COMPLETED depending on
    whether anything here failed or was skipped.
    """
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    result = await dsr_run_service.record_execution_report(
        db, request, payload.items, actor_user_id=uuid.UUID(user.user_id),
    )
    await db.commit()
    return {
        "recorded": len(result["executions"]),
        "case_closed": result["closed"],
        "case": await _case_with_identity(db, request),
    }


@router.post("/requests/{request_id}/evidence/purge")
async def purge_pushed_evidence(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Clear the encrypted raw package(s) POST /evidence stored for this case.

    Refused unless the case is terminal (completed/partially_completed/rejected/
    cancelled/expired) -- the raw payload may still be needed while the case is
    open (a re-plan can read dsr_evidence, which this never touches, but a
    reviewer investigating a push itself may still need the original). `/complete`
    already calls this automatically when it closes a case COMPLETED or
    PARTIALLY_COMPLETED; this exists for every other terminal path, and for an
    operator who wants it purged sooner.
    """
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    if not lifecycle.is_terminal(request.status):
        raise CaseNotReadyError(
            f"case {request.reference} is {request.status!r}, not terminal; evidence may "
            "only be purged once the case is closed"
        )
    purged = await evidence_push_service.purge(db, request.id, org_id)
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action=case_vocab.AUDIT_EVIDENCE_PURGED, entity_type=case_vocab.AUDIT_ENTITY,
        entity_id=request.id, after={"pushes_purged": purged},
    )
    await db.commit()
    return {"pushes_purged": purged}


# ── Plan, review, approval ───────────────────────────────────────────────────────

@router.get("/requests/{request_id}/plan")
async def get_plan(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    return await _plan_response(db, request, org_id)


def _action_dict(a) -> dict:
    """One action, in the shape both the plan view and a push-mode execution
    manifest return it. `data_source_id is None` is how a reader (or a future
    maintainer) tells a pushed-evidence action apart from a connector-backed one --
    the former has no registered source to trace back to."""
    return {
        "id": str(a.id), "source": a.source_name, "table": a.table_name,
        "operation": a.operation, "payload": a.operation_payload,
        "reason": a.reason, "expected_result": a.expected_result,
        "risk": a.risk, "requires_approval": a.requires_approval,
        "status": a.status, "blocked_reason": a.blocked_reason,
        "requester_explanation": a.requester_explanation,
        "record_reference": a.record_reference,
        "pushed_evidence": a.data_source_id is None,
    }


async def _plan_response(db: AsyncSession, request, org_id: uuid.UUID) -> dict:
    plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    if plan is None:
        return {"plan": None, "actions": [], "decisions": None}

    actions = await dsr_repository.list_actions(db, plan.id, org_id)
    return {
        "plan": {
            "id": str(plan.id), "version": plan.version, "status": plan.status,
            "summary": plan.summary, "requires_approval": plan.requires_approval,
            "constraints_evaluated": plan.constraints_evaluated,
        },
        "actions": [_action_dict(a) for a in actions],
        "decisions": await approval_service.plan_decision_summary(db, request, plan.id),
    }


@router.post("/requests/{request_id}/plan")
async def build_plan_from_selections(
    request_id: uuid.UUID,
    payload: PlanSelections,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Build (or rebuild) the action plan from the requester's per-record choices.

    This is what makes the email-first flow possible: the person looks at what was
    actually found and decides record by record, instead of the plan being inferred
    from one sentence typed at intake. A previous plan is superseded rather than
    edited, so an approval already given never silently attaches to different work.

    Every selection must name evidence belonging to THIS case -- an evidence id from
    somewhere else is rejected rather than ignored, because silently dropping it
    would produce a plan that does not match what the person chose.
    """
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)

    # Selections describe records; records are only readable once identity is
    # established, so the same gate applies here as to the search itself.
    await identity_service.assert_identity_satisfied(db, request)

    known = {str(e.id) for e in await dsr_repository.list_evidence(db, request.id, org_id)}
    unknown = [str(s.evidence_id) for s in payload.selections if str(s.evidence_id) not in known]
    if unknown:
        raise CaseNotReadyError(
            f"{len(unknown)} selection(s) name evidence that does not belong to case "
            f"{request.reference}"
        )

    selections = {
        str(s.evidence_id): {"action": s.action, "corrections": s.corrections or {}}
        for s in payload.selections
    }
    grants = await dsr_run_service.grants_for(db, org_id)
    plan, actions = await planning_service.build_plan(
        db, request, grants=grants, selections=selections,
        retention_rules=await dsr_run_service.retention_rules_for(db, org_id),
    )

    # Not guarded by can_transition: a silently-skipped move here is how a case ends
    # up claiming APPROVED while freshly-planned work still awaits a decision. If the
    # move is genuinely illegal that is a bug worth surfacing, not swallowing.
    next_status = dsr_run_service.next_status_after_planning(plan, actions)
    if next_status != request.status:
        await case_service.transition(
            db, request, next_status,
            actor_user_id=uuid.UUID(user.user_id),
            audit_action=case_vocab.AUDIT_ACTION_PLANNED,
            detail={
                "plan_id": str(plan.id), "version": plan.version,
                "action_count": len(actions),
                "selected": _selection_counts(payload.selections),
            },
        )
    await db.commit()
    return await _plan_response(db, request, org_id)


def _selection_counts(selections: list[RecordSelection]) -> dict:
    """The live summary the review screen shows, counted from what was actually
    submitted rather than tallied in the browser."""
    counts = dict.fromkeys(sorted(case_vocab.SELECTIONS), 0)
    for s in selections:
        counts[s.action] += 1
    return counts


@router.post("/requests/{request_id}/actions/{action_id}/decision")
async def decide_action(
    request_id: uuid.UUID,
    action_id: uuid.UUID,
    payload: Decision,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    approval = await approval_service.decide_action(
        db, request, action_id,
        reviewer_user_id=uuid.UUID(user.user_id),
        decision=payload.decision,
        reason=payload.reason,
        edited_payload=payload.edited_payload,
    )

    # Once every action is decided, move the case to APPROVED so execution becomes
    # eligible. Half-decided plans stay put -- executing some actions while others
    # await review is how a requester gets a partial answer nobody chose to give.
    plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    summary = await approval_service.plan_decision_summary(db, request, plan.id) if plan else {}
    if summary.get("ready_to_execute") and request.status == case_vocab.APPROVAL_REQUIRED:
        await case_service.transition(
            db, request, case_vocab.APPROVED, actor_user_id=uuid.UUID(user.user_id),
            audit_action=case_vocab.AUDIT_APPROVED,
        )
    elif summary.get("nothing_to_execute") and request.status == case_vocab.APPROVAL_REQUIRED:
        # Everything was rejected or blocked. The case still owes the requester an
        # answer explaining that (§47).
        await case_service.transition(
            db, request, case_vocab.RESPONSE_PENDING, actor_user_id=uuid.UUID(user.user_id),
        )
    await db.commit()
    return {
        "approval_id": str(approval.id),
        "decision": approval.decision,
        "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        "decisions": summary,
        "case": await _case_with_identity(db, request),
    }


# ── Execution ────────────────────────────────────────────────────────────────────

@router.post("/requests/{request_id}/execute")
async def execute(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Queue execution of the approved actions -- or, when every runnable action
    came from PUSHED evidence (no connector, no credential this agent could use to
    write to that source), return them as an execution manifest instead, for
    Consiva to carry out and report back on via POST /execution-report. See
    dsr_run_service.issue_execution_manifest's docstring for why `execute` must
    not attempt the erasure itself in that case.

    Refused unless the case is APPROVED. Safe to call twice: a connector-driven
    action claims an idempotency key before it does anything (§25), and reissuing
    a manifest is idempotent by construction -- nothing changes until Consiva
    reports back.
    """
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    if request.status != case_vocab.APPROVED:
        raise CaseNotReadyError(
            f"case {request.reference} is {request.status}; execution requires an "
            "approved plan"
        )

    plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    actions = await dsr_repository.list_actions(db, plan.id, org_id) if plan else []
    runnable = [
        a for a in actions
        if a.status == "approved" or (a.status == "proposed" and not a.requires_approval)
    ]
    if runnable and all(a.data_source_id is None for a in runnable):
        manifest = await dsr_run_service.issue_execution_manifest(
            db, request, actor_user_id=uuid.UUID(user.user_id)
        )
        await db.commit()
        return {
            "mode": "push",
            "manifest": [_action_dict(a) for a in manifest],
            "case": await _case_with_identity(db, request),
        }

    job = await queue.enqueue(
        db, org_id=request.org_id, job_type="dsr_execute",
        payload={"request_id": str(request.id), "org_id": str(request.org_id)},
    )
    await audit_service.record(
        db, org_id=request.org_id, actor_user_id=uuid.UUID(user.user_id),
        action=case_vocab.AUDIT_ACTION_STARTED, entity_type=case_vocab.AUDIT_ENTITY,
        entity_id=request.id, after={"job_id": str(job.id)},
    )
    await db.commit()
    return {"mode": "connector", "job_id": str(job.id), "case": await _case_with_identity(db, request)}


@router.get("/requests/{request_id}/outcome")
async def get_outcome(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """What actually happened to this case, stage by stage: the search, the approvals, the
    execution (counting only actions whose read-back PASSED) and one closure verdict.

    This is the endpoint a portal should read before it shows a request as resolved. A found
    record, a drafted response or an attempted action is never a resolution;
    `portal_may_show_resolved` is true only for a verified outcome.
    """
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    runs = await dsr_repository.list_search_runs(db, request.id, org_id)
    evidence = await dsr_repository.list_evidence(db, request.id, org_id)
    plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    actions = await dsr_repository.list_actions(db, plan.id, org_id) if plan else []
    executions = await dsr_repository.list_executions(db, request.id, org_id)
    verification = await dsr_repository.get_latest_identity_verification(db, request.id, org_id)
    result = outcome_service.build_outcome(request, runs, len(evidence), actions, executions)
    result["identity_status"] = identity_service.effective_status(verification)
    return result


class ReconcileItem(BaseModel):
    #: The portal's own request id -- the idempotency_key the case was imported under.
    client_reference: str = Field(min_length=1, max_length=200)
    portal_status: str = Field(min_length=1, max_length=60)
    portal_identity_verified: bool | None = None


class ReconcileRequest(BaseModel):
    items: list[ReconcileItem] = Field(min_length=1, max_length=200)


@router.post("/requests/reconcile")
async def reconcile_requests(
    payload: ReconcileRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Compare a portal's view of its requests with this agent's cases. READ-ONLY.

    Reports every disagreement (status, identity, a case that was never imported) and changes
    nothing on either side: which system is right is a decision for a person, and overwriting a
    record would destroy the evidence of the mismatch. See outcome_service.PORTAL_EXPECTATIONS
    for the status mapping this applies.
    """
    org_id = uuid.UUID(user.org_id)
    results = []
    for item in payload.items:
        request = await dsr_repository.find_request_by_idempotency_key(db, org_id, item.client_reference)
        satisfied = None
        if request is not None:
            verification = await dsr_repository.get_latest_identity_verification(db, request.id, org_id)
            satisfied = identity_service.is_satisfied(verification)
        results.append(outcome_service.reconcile_item(
            client_reference=item.client_reference, portal_status=item.portal_status,
            portal_identity_verified=item.portal_identity_verified,
            request=request, identity_satisfied=satisfied,
        ))
    return {
        "checked": len(results),
        "mismatches": sum(1 for r in results if r["agrees"] is False),
        "not_found": sum(1 for r in results if not r["found"]),
        "unmapped": sum(1 for r in results if r["found"] and r["agrees"] is None),
        "results": results,
    }


@router.post("/requests/{request_id}/retry-execution")
async def retry_execution(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Reopen a case whose execution failed so its failed actions can run again.

    Moves FAILED -> REVIEW_REQUIRED -> APPROVED (or APPROVAL_REQUIRED when an
    approval has lapsed) through the normal state machine; call POST /execute
    afterwards. Refused unless the case failed during execution.
    """
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    await dsr_run_service.reopen_failed_execution(
        db, request, actor_user_id=uuid.UUID(user.user_id)
    )
    await db.commit()
    return await _case_with_identity(db, request)


@router.get("/requests/{request_id}/executions")
async def list_executions(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    rows = await dsr_repository.list_executions(db, request.id, org_id)
    return [
        {
            "id": str(e.id), "action_id": str(e.action_id), "status": e.status,
            "rows_affected": e.rows_affected,
            # Deliberately two separate fields: "the write ran" and "a read-back
            # confirmed it" are different claims and the UI must show both (§23).
            "verification_status": e.verification_status,
            "verification_detail": e.verification_detail,
            "verified_at": e.verified_at.isoformat() if e.verified_at else None,
            "error_code": e.error_code, "error_detail": e.error_detail,
            "attempts": e.attempts,
        }
        for e in rows
    ]


# ── Response ─────────────────────────────────────────────────────────────────────

@router.post("/requests/{request_id}/response", status_code=status.HTTP_201_CREATED)
async def generate_response(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    # Refused, not drafted, until the requester is verified and a search has finished: the letter
    # states what was found, and before that there is nothing true to state.
    await response_service.assert_ready_to_draft(db, request)
    response = await response_service.build_response(
        db, request, actor_user_id=uuid.UUID(user.user_id)
    )
    await db.commit()
    return {
        "id": str(response.id), "version": response.version, "status": response.status,
        "body_text": response.body_text, "grounded_facts": response.grounded_facts,
        "drafted_by_model": response.drafted_by_model,
    }


@router.get("/requests/{request_id}/response")
async def get_response(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict | None:
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    response = await dsr_repository.get_latest_response(db, request.id, org_id)
    if response is None:
        return None
    return {
        "id": str(response.id), "version": response.version, "status": response.status,
        "body_text": response.body_text, "grounded_facts": response.grounded_facts,
        "drafted_by_model": response.drafted_by_model,
        "sent_at": response.sent_at.isoformat() if response.sent_at else None,
    }


@router.post("/requests/{request_id}/complete")
async def complete_case(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Mark the response sent and close the case.

    Requires a response to exist: a case cannot be completed without the requester
    having been answered, which is why COMPLETED is reachable only from
    RESPONSE_PENDING in the state machine.

    Refused unless the case is CURRENTLY at RESPONSE_PENDING. This is deliberately
    stricter than "a response exists": PARTIALLY_COMPLETED is one of the exception
    statuses the state machine allows from ANY non-terminal status (lifecycle's
    `_ALWAYS_REACHABLE`), so without this check a case still EXECUTING (or pulled
    back into APPROVAL_REQUIRED by a re-plan) could be closed PARTIALLY_COMPLETED
    on the strength of a stale response left over from an earlier round, while its
    actions were still unresolved -- exactly the silent, premature closure §47
    forbids.

    Closes as PARTIALLY_COMPLETED when any action was blocked, rejected, or failed.
    Telling a requester their case is "completed" when one of their records was
    retained under a policy is telling them something untrue about their own data
    (§47).
    """
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    if request.status != case_vocab.RESPONSE_PENDING:
        raise CaseNotReadyError(
            f"case {request.reference} is {request.status}; completion requires the case "
            f"to be at {case_vocab.RESPONSE_PENDING} with its actions resolved"
        )
    response = await dsr_repository.get_latest_response(db, request.id, org_id)
    if response is None:
        raise CaseNotReadyError(
            f"case {request.reference} has no response; generate one before completing it"
        )
    current_plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    unresolved = [
        a for a in (
            await dsr_repository.list_actions(db, current_plan.id, org_id) if current_plan else []
        )
        # Approved/executing means authorized work that has no recorded outcome. It is
        # neither done nor deliberately skipped, so the case is not finished.
        if a.status in ("approved", "executing")
        or (a.status == "proposed" and not a.requires_approval)
    ]
    if unresolved:
        raise CaseNotReadyError(
            f"case {request.reference} still has {len(unresolved)} approved action(s) with "
            "no recorded outcome; execute them (or report their result) before completing"
        )
    # An erasure or correction is not finished while a processor holding the same data has not even
    # been told (migration 0067). Generating is idempotent, so a task nobody created yet still counts.
    tasks = await processor_coordination_service.generate_tasks(
        db, request, actor_user_id=uuid.UUID(user.user_id),
    )
    untold = processor_coordination_service.pending(tasks)
    if untold:
        raise CaseNotReadyError(
            f"case {request.reference}: these processors received the data and have not been asked "
            f"to act yet: {', '.join(t.processor_name for t in untold)}. Record that each was told "
            "(or why it does not apply) under Processor tasks, then draft the response again."
        )
    if tasks and response.created_at is not None and any(
        (t.updated_at or t.created_at) and (t.updated_at or t.created_at) > response.created_at for t in tasks
    ):
        raise CaseNotReadyError(
            f"case {request.reference}: processor tasks changed after the response was drafted. "
            "Draft the response again so the letter says what was actually done."
        )
    response.status = "sent"
    response.sent_at = datetime.now(UTC)
    response.approved_by_user_id = uuid.UUID(user.user_id)
    await db.flush()

    plan = await dsr_repository.get_current_plan(db, request.id, org_id)
    actions = await dsr_repository.list_actions(db, plan.id, org_id) if plan else []
    # "rejected" (a reviewer explicitly declined the action) is folded into
    # `blocked`: both mean a record was deliberately left unchanged, and excluding
    # rejected actions here would let a case with one rejected action close as a
    # plain COMPLETED -- see dsr_run_service.closing_status's docstring.
    blocked = sum(1 for a in actions if a.status in ("blocked", "rejected"))
    failed = sum(1 for a in actions if a.status == "failed")
    closing = dsr_run_service.closing_status(blocked=blocked, failed=failed)

    await case_service.transition(
        db, request, closing,
        actor_user_id=uuid.UUID(user.user_id),
        audit_action=(
            case_vocab.AUDIT_COMPLETED if closing == case_vocab.COMPLETED
            else case_vocab.AUDIT_PARTIALLY_COMPLETED
        ),
        # PARTIALLY_COMPLETED is one of the statuses the state machine requires a
        # reason for, so the case row says which half did not happen.
        error_code=None if closing == case_vocab.COMPLETED else case_vocab.ERR_ACTION_PARTIAL,
        error_detail=(
            None if closing == case_vocab.COMPLETED
            else f"{blocked} action(s) blocked or rejected, {failed} failed; see the plan for reasons"
        ),
        detail={"blocked": blocked, "failed": failed, "response_id": str(response.id)},
    )
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action=case_vocab.AUDIT_RESPONSE_SENT, entity_type=case_vocab.AUDIT_ENTITY,
        entity_id=request.id,
        after={"response_id": str(response.id), "version": response.version},
    )

    # The case just became terminal. Any raw pushed-evidence package is purged
    # here automatically -- dsr_evidence (what the engine actually reasoned over)
    # is untouched, so nothing above (the response, the audit trail) depended on
    # it still existing.
    purged = await evidence_push_service.purge(db, request.id, org_id)
    if purged:
        await audit_service.record(
            db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
            action=case_vocab.AUDIT_EVIDENCE_PURGED, entity_type=case_vocab.AUDIT_ENTITY,
            entity_id=request.id, after={"pushes_purged": purged},
        )

    # Deliver the letter. A send that did not happen is reported, not hidden, and does not undo
    # the completion: the letter can be sent again (POST /response/send) or delivered by hand.
    delivery = await _email_response(db, request, response, uuid.UUID(user.user_id))
    await db.commit()
    return {**await _case_with_identity(db, request), "response_delivery": delivery}


async def _email_response(db: AsyncSession, request, response, actor: uuid.UUID) -> dict:
    subject, body = notification_service.response_message(
        request, response.body_text, await notification_service.organization_name(db, request.org_id),
    )
    return await notification_service.notify(
        db, request, kind=notification_service.KIND_RESPONSE, subject=subject, body=body,
        actor_user_id=actor, response_id=response.id,
    )


class ProcessorTaskUpdate(BaseModel):
    status: str = Field(pattern="^(notified|confirmed|not_applicable)$")
    contact: str | None = Field(default=None, max_length=320)
    note: str | None = Field(default=None, max_length=2000)


@router.get("/requests/{request_id}/processor-tasks")
async def list_processor_tasks(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """The processors that must also erase or correct the requester's data. Missing tasks are
    created first (idempotent), from verified changes and the approved processing records."""
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    tasks = await processor_coordination_service.generate_tasks(
        db, request, actor_user_id=uuid.UUID(user.user_id),
    )
    await db.commit()
    return [processor_coordination_service.task_view(t) for t in tasks]


@router.post("/requests/{request_id}/processor-tasks/{task_id}")
async def update_processor_task(
    request_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: ProcessorTaskUpdate,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Record that a processor was told, confirmed it acted, or does not apply -- with the evidence."""
    request = await case_service.get_case_or_raise(db, request_id, uuid.UUID(user.org_id))
    task = await processor_coordination_service.update_task(
        db, request, task_id, status=payload.status, contact=payload.contact, note=payload.note,
        actor_user_id=uuid.UUID(user.user_id),
    )
    await db.commit()
    return processor_coordination_service.task_view(task)


@router.get("/requests/{request_id}/processing-context")
async def get_processing_context(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """For a reviewer, before the letter is drafted: which approved processing records explain the
    tables the requester's data was found in (purpose, retention, who receives it), and which
    tables no approved record covers yet. Read-only; reads Agent 2's approved ROPA."""
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    identity_service.assert_authority_satisfied(request)
    evidence = await dsr_repository.list_evidence(db, request.id, org_id)
    context = await processing_context_service.context_for_case(db, request, evidence)
    return {
        "activities": context["activities"],
        "undocumented": [{"source": s, "table": t} for s, t in context["undocumented"]],
    }


@router.post("/requests/{request_id}/response/send")
async def send_response_again(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Email the latest response letter again (after a failed send, or once a mail server is set).
    Only for a closed case: an open case's letter is still being prepared and is sent on completion."""
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    if not lifecycle.is_terminal(request.status):
        raise CaseNotReadyError(
            f"case {request.reference} is still open; its letter is emailed when the case is completed"
        )
    response = await dsr_repository.get_latest_response(db, request.id, org_id)
    if response is None or response.status != "sent":
        raise CaseNotReadyError(f"case {request.reference} has no completed response to send")
    delivery = await _email_response(db, request, response, uuid.UUID(user.user_id))
    await db.commit()
    return delivery


@router.get("/requests/{request_id}/notifications")
async def list_case_notifications(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Every message this case tried to send to the requester, and what happened to each."""
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    rows = await dsr_repository.list_notifications(db, request.id, org_id)
    return [notification_service.notification_view(r) for r in rows]


# ── Configuration: authorized sources and retention rules ────────────────────────
#
# Before these existed both were written straight to the table by hand, which meant no
# validation, no audit entry, and no way for an administrator to see what a source was
# actually permitted to do. Both are admin-only: they decide what the agent may read
# and what it may erase.

@router.put("/processing-records")
async def put_processing_records(
    payload: platform_records_service.PlatformRecords,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """The platform's record of processing for one source (the Purpose Classifier's
    reviewer-confirmed purposes), stored as approved ROPA records so access letters (s.11(1))
    and processor tasks can use them. Administrators only."""
    _require_admin(user)
    out = await platform_records_service.sync(
        db, uuid.UUID(user.org_id), payload, actor_user_id=uuid.UUID(user.user_id)
    )
    await db.commit()
    return {"source_name": payload.source_name, **out}


def _require_admin(user: CurrentUser) -> None:
    """Configuration changes what the agent is allowed to touch, so they are not
    something an ordinary member may do. A token with no role is not an admin."""
    if user.role != "admin":
        raise AdminRequiredError(
            "changing DSR source authorization or retention policy requires an "
            "administrator"
        )


@router.get("/config/sources")
async def list_source_authorizations(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """What each source is permitted to do. Never returns a credential -- the row holds
    only the NAME of one, and even that is reported as a boolean.

    Looks up every org's source once (list_data_sources), not once per
    authorization row -- an org with N authorized sources previously cost N+1
    queries here (one per row via get_data_source) for no reason, since every
    row's source is necessarily in this same org's source list anyway."""
    org_id = uuid.UUID(user.org_id)
    rows = await dsr_repository.list_source_authorizations(db, org_id)
    sources_by_id = {s.id: s for s in await ropa_repository.list_data_sources(db, org_id)}
    out = []
    for a in rows:
        source = sources_by_id.get(a.data_source_id)
        out.append({
            "id": str(a.id),
            "data_source_id": str(a.data_source_id),
            "source_name": source.name if source else None,
            "searchable_tables": a.searchable_tables,
            "identity_tables": a.identity_tables,
            "identifier_columns": a.identifier_columns,
            "returnable_columns": a.returnable_columns,
            "record_key_columns": a.record_key_columns,
            "erasable_columns": a.erasable_columns,
            "allow_execution": a.allow_execution,
            "write_credential_configured": bool(
                a.write_credential_ref or getattr(a, "write_credential_ciphertext", None)
            ),
            "write_credential_stored": bool(getattr(a, "write_credential_ciphertext", None)),
            "enabled": a.enabled,
        })
    return out


@router.put("/config/sources", status_code=status.HTTP_200_OK)
async def put_source_authorization(
    payload: SourceAuthorizationIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Replace a source's DSR authorization.

    Validated through the SAME resolver the connector uses, before it is stored. A
    configuration that would fail at search time -- a malformed identifier, an identity
    table outside the searchable set -- is rejected here instead, where an
    administrator can see why.
    """
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    source = await ropa_repository.get_data_source(db, payload.data_source_id, org_id)
    if source is None:
        raise DsrNotFoundError(f"data source {payload.data_source_id} not found")
    if source.connector not in SUPPORTED_CONNECTORS:
        raise SourceNotAuthorizedError(
            f"source {source.name!r} uses connector {source.connector!r}, which DSR "
            f"cannot search -- supported connectors are {sorted(SUPPORTED_CONNECTORS)}"
        )

    candidate = SimpleNamespace(
        enabled=True,
        searchable_tables=payload.searchable_tables,
        identity_tables=payload.identity_tables,
        identifier_columns=payload.identifier_columns,
        returnable_columns=payload.returnable_columns,
        record_key_columns=payload.record_key_columns,
        erasable_columns=payload.erasable_columns,
        allow_execution=payload.allow_execution,
        write_credential_ref=payload.write_credential_ref,
        write_credential_ciphertext=None,
    )
    authorization.resolve(candidate, source_name=source.name)  # raises on anything invalid
    # Encrypted here, at the boundary: the plaintext lives only as long as this call and
    # is never put on the row, in the audit trail, or in the response.
    write_ciphertext = (
        encrypt_credential(payload.write_secret.get_secret_value())
        if payload.write_secret and payload.write_secret.get_secret_value() else None
    )

    row = await dsr_repository.upsert_source_authorization(
        db, org_id=org_id, data_source_id=payload.data_source_id,
        searchable_tables=payload.searchable_tables,
        identity_tables=payload.identity_tables,
        identifier_columns=payload.identifier_columns,
        returnable_columns=payload.returnable_columns,
        record_key_columns=payload.record_key_columns,
        erasable_columns=payload.erasable_columns,
        allow_execution=payload.allow_execution,
        write_credential_ref=payload.write_credential_ref,
        write_credential_ciphertext=write_ciphertext,
        clear_write_credential=payload.clear_write_secret,
    )
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="dsr.source_authorization_changed",
        entity_type="dsr_source_authorization", entity_id=row.id,
        after={
            "source": source.name,
            "searchable_tables": payload.searchable_tables,
            "allow_execution": payload.allow_execution,
            # The NAME only. The secret itself never enters the audit trail -- only the
            # fact that one was stored or cleared.
            "write_credential_ref": payload.write_credential_ref,
            "write_secret_changed": bool(write_ciphertext) or payload.clear_write_secret,
        },
    )
    await db.commit()
    return {"id": str(row.id), "source_name": source.name, "allow_execution": row.allow_execution}


@router.post("/config/sources/{data_source_id}/test")
async def test_source_connection(
    data_source_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Check a source's DSR configuration against the real database, read-only.

    Connects with the read credential and confirms every allowlisted table and column
    exists and is selectable (LIMIT 0 -- no row is read). Reports a per-table result and
    whether a write credential resolves, never a credential or a row.

    A passing result means the CONFIGURATION is usable. It does not prove a search finds
    the right person, that an execution verifies, or that anything reached the portal --
    `proves` and `does_not_prove` say so in the response rather than leaving it implied.
    """
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    source = await ropa_repository.get_data_source(db, data_source_id, org_id)
    if source is None:
        raise DsrNotFoundError(f"data source {data_source_id} not found")
    row = await dsr_repository.get_source_authorization(db, data_source_id, org_id)
    if row is None:
        raise SourceNotAuthorizedError(
            f"source {source.name!r} has no DSR authorization yet; authorize its tables and "
            "columns with PUT /config/sources first"
        )

    try:
        # Built inside the try: a missing credential or malformed config is exactly what
        # a health check exists to report, so it is a result here, not an error response.
        connector = build_connector(
            data_source=source, authorization=row, for_execution=bool(row.allow_execution),
        )
        report = await connector.check_health()
        healthy, failure = report["all_tables_ok"], None
    except DsrError as exc:
        report, healthy, failure = {"reachable": False, "tables": []}, False, exc.code

    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="dsr.source_connection_tested", entity_type="dsr_source_authorization",
        entity_id=row.id, after={"source": source.name, "healthy": healthy, "error_code": failure},
    )
    await db.commit()
    return {
        "source_name": source.name,
        "healthy": healthy,
        "error_code": failure,
        **report,
        "proves": "the source is reachable and every allowlisted table and column is selectable",
        "does_not_prove": (
            "that a search matches the right person, that an execution verifies, or that the "
            "result reaches the portal"
        ),
    }


@router.post("/config/sources/{data_source_id}/revoke")
async def revoke_source(
    data_source_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Withdraw a source from DSR: disable its authorization, switch execution off and delete
    its stored write credential. The read allowlists are kept for the administrator to review.
    Cases already in flight that depend on this source will stop at their next search or
    execution rather than use a revoked authorization."""
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    source = await ropa_repository.get_data_source(db, data_source_id, org_id)
    if source is None:
        raise DsrNotFoundError(f"data source {data_source_id} not found")
    row = await dsr_repository.revoke_source_authorization(
        db, org_id=org_id, data_source_id=data_source_id
    )
    if row is None:
        raise DsrNotFoundError(f"source {source.name!r} has no DSR authorization to revoke")
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="dsr.source_authorization_revoked", entity_type="dsr_source_authorization",
        entity_id=row.id, after={"source": source.name, "write_credentials_cleared": True},
    )
    await db.commit()
    return {"source_name": source.name, "enabled": False, "allow_execution": False}


class SlaSettingIn(BaseModel):
    """One request type's response deadline. `sla_days: null` returns the type to the default."""

    request_type: str = Field(min_length=1, max_length=40)
    sla_days: int | None = Field(default=None, ge=1, le=365)


@router.get("/config/sla")
async def get_sla_policy(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Every request type's deadline as it stands for this organisation: its days, whether that is
    the default or the organisation's own, and the legal ceiling where the law sets one."""
    return sla_service.policy_view(await dsr_repository.get_sla_overrides(db, uuid.UUID(user.org_id)))


@router.put("/config/sla")
async def set_sla_policy(
    payload: SlaSettingIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Set (or reset) one request type's deadline. Admin only; audited. Applies to cases classified
    from now on -- an open case keeps the due date it was given."""
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    if payload.sla_days is not None:
        sla_service.validate_days(payload.request_type, payload.sla_days)
    elif payload.request_type not in case_vocab.CLASSIFIABLE_TYPES:
        raise CaseNotReadyError(f"{payload.request_type!r} is not a DSR request type")
    before = await dsr_repository.get_sla_overrides(db, org_id)
    await dsr_repository.upsert_sla_setting(
        db, org_id=org_id, request_type=payload.request_type, sla_days=payload.sla_days,
        updated_by_user_id=uuid.UUID(user.user_id),
    )
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        # An organisation-level setting: the organisation is the entity it belongs to.
        action="dsr.sla_setting_changed", entity_type="dsr_sla_setting", entity_id=org_id,
        before={"request_type": payload.request_type, "sla_days": before.get(payload.request_type)},
        after={"request_type": payload.request_type, "sla_days": payload.sla_days},
    )
    await db.commit()
    return sla_service.policy_view(await dsr_repository.get_sla_overrides(db, org_id))


@router.get("/config/retention")
async def list_retention(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    rows = await dsr_repository.list_retention_rules(db, uuid.UUID(user.org_id))
    return [
        {
            "id": str(r.id), "table_name": r.table_name, "date_column": r.date_column,
            "retention_days": r.retention_days, "authority": r.authority,
            "applies_to_operations": r.applies_to_operations,
            "data_source_id": str(r.data_source_id) if r.data_source_id else None,
            "scope": "source" if r.data_source_id else "organisation",
            "notes": r.notes, "enabled": r.enabled,
        }
        for r in rows
    ]


@router.put("/config/retention", status_code=status.HTTP_200_OK)
async def put_retention_rule(
    payload: RetentionRuleIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    row = await dsr_repository.upsert_retention_rule(
        db, org_id=org_id, table_name=payload.table_name, date_column=payload.date_column,
        retention_days=payload.retention_days, authority=payload.authority,
        data_source_id=payload.data_source_id,
        applies_to_operations=payload.applies_to_operations,
        notes=payload.notes, created_by_user_id=uuid.UUID(user.user_id),
    )
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="dsr.retention_rule_changed",
        entity_type="dsr_retention_rule", entity_id=row.id,
        after={
            "table": payload.table_name, "retention_days": payload.retention_days,
            "authority": payload.authority,
        },
    )
    await db.commit()
    return {"id": str(row.id), "table_name": row.table_name, "authority": row.authority}


@router.delete("/config/retention/{rule_id}", status_code=status.HTTP_200_OK)
async def disable_retention_rule(
    rule_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Disables rather than deletes. A rule that blocked an erasure last month is part
    of why that case ended as it did, and the audit trail refers to it."""
    _require_admin(user)
    org_id = uuid.UUID(user.org_id)
    if not await dsr_repository.delete_retention_rule(db, rule_id, org_id):
        raise DsrNotFoundError(f"retention rule {rule_id} not found")
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="dsr.retention_rule_disabled",
        entity_type="dsr_retention_rule", entity_id=rule_id, after={"enabled": False},
    )
    await db.commit()
    return {"id": str(rule_id), "enabled": False}


# ── Audit timeline ───────────────────────────────────────────────────────────────

@router.get("/requests/{request_id}/audit")
async def case_audit(
    request_id: uuid.UUID,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """The case timeline, read from the SHARED append-only audit_logs table. There is
    no separate DSR event log -- this is the same table Agent 1's decisions land in."""
    org_id = uuid.UUID(user.org_id)
    request = await case_service.get_case_or_raise(db, request_id, org_id)
    rows = await dsr_repository.list_case_audit(db, request.id, org_id)
    return [
        {
            "id": str(r.id), "action": r.action, "actor_user_id": str(r.actor_user_id) if r.actor_user_id else None,
            "before": r.before, "after": r.after,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]

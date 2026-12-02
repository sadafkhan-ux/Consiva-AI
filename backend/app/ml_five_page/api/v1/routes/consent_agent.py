"""The /consent-agent integration API.

A translation layer over the existing Consent Agent, not a second implementation of
it. Every request here ends up in the same `scan_service.request_scan` the console
uses, enqueued on the same `agent_jobs` queue, executed by the same worker, and read
back through the same row-level-security-scoped session. Nothing in this module
scans, classifies, retrieves or reasons.

What it adds is the contract an external caller needs and the console does not:
one call instead of two (the console drives crawl and analysis separately, an
integrator wants to POST a URL and poll), a single status field instead of three
that can disagree, an idempotency key, an hourly quota, optional webhooks, and a
stable machine-readable error envelope.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.ml_five_page.api.v1.schemas.consent_agent import (
    ApiError,
    CancelResponse,
    CreateScanRequest,
    CreateScanResponse,
    FindingsResponse,
    ScanListResponse,
    ScanResultResponse,
    ScanStatusResponse,
    SummaryResponse,
)
from app.ml_five_page.api.v1.routes import consent_scans as _cs
from app.ml_five_page.api.v1.routes import consent_findings as _cf
from app.api.v1.routes import websites as _ws
from app.ml_five_page.api.v1.routes.consent_scans import AssessmentResponse, get_scan_assessment as _console_assessment
from app.config import get_settings
from app.ml_five_page.scoring.sector import SECTORS
from app.core.exceptions import ConsivaError, InvalidUrlError, NotFoundError, RateLimitExceededError

# `get_caller`, not `get_current_user`: these endpoints accept either a signed-in
# person or a long-lived service key, because a website integration cannot re-enter a
# password every twelve hours and a login token that never expired would be a password
# nobody could rotate. Both paths produce the same CurrentUser, so nothing below reads
# the caller differently. See core/integration_auth.get_caller.
from app.core.integration_auth import get_application_scan_caller, get_caller
from app.core.security import CurrentUser, get_current_user
from app.db.session import get_db
from app.jobs import queue
from app.ml_five_page.scanner import scan_profiles
from app.services import agent_webhook_service, audit_service, webhook_service
from app.ml_five_page.services import scan_service
from app.ml_five_page.services import consent_agent_api_service as api_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/ml-five-page-agent",
    tags=["ML Five-Page Scan API"],
    responses={
        400: {"model": ApiError, "description": "Malformed request or unsafe URL"},
        401: {"model": ApiError, "description": "Missing or invalid credentials"},
        403: {"model": ApiError, "description": "Not authorized for this domain or scan"},
        404: {"model": ApiError, "description": "No such scan in this organisation"},
        409: {"model": ApiError, "description": "Conflicts with the scan's current state"},
        429: {"model": ApiError, "description": "Rate limit or quota exceeded"},
    },
)


class ScanConflictError(ConsivaError):
    """The scan exists but is not in a state this operation accepts."""

    status_code = 409


class ApplicationScanNotPermittedError(ConsivaError):
    """The caller may use the web profile but not the application profile.

    403: authenticated, but not allowed. The application profile has no fixed page cap, so it is
    limited to organisation administrators and to service keys explicitly granted
    `consent:scan:application`.
    """

    status_code = 403


class WebhookNotConfiguredError(ConsivaError):
    """A webhook was requested on a deployment that cannot sign one.

    501 rather than 400: the request is valid and the caller can do nothing to fix it.
    It is the server that is missing a capability, and saying 400 would send an
    integrator hunting for a mistake in their own payload.
    """

    status_code = 501


async def _load_scan(db: AsyncSession, scan_id: uuid.UUID, user: CurrentUser):
    """Fetch a scan, scoped to the caller's organisation.

    Tenant isolation here is belt AND braces: this query filters on org_id, and the
    session it runs in is subject to row-level security (migration 0018) which makes a
    foreign-organisation row unreadable even if this filter were ever dropped. A caller
    asking for another tenant's scan gets 404, not 403 -- confirming existence would
    leak that the id is real.
    """
    scan = await scan_service.scan_repository.get_scan(db, scan_id, uuid.UUID(user.org_id))
    if scan is None:
        raise NotFoundError(f"Scan {scan_id} not found")
    return scan


def _clamp_options(body: CreateScanRequest, profile: scan_profiles.ScanProfile | None = None) -> dict:
    """The caller's requested options, reduced to what the server will actually do.

    Clamped rather than rejected: an integrator asking for 100 pages on a web scan wants a
    scan, not a 400. The effective values are stored on the scan and returned in the result,
    so the response always says what really ran instead of echoing back what was asked for.

    The page limit comes from the PROFILE the server chose, never from the request: the
    request's `max_pages` can only lower it (ScanProfile.effective_max_pages). `profile=None`
    is the web profile, so any caller that does not name one gets the small limit.
    """
    profile = profile or scan_profiles.resolve_profile(scan_profiles.WEB)
    requested = body.scan_options
    states = requested.scan_consent_states
    crawl = {}
    if profile.name == scan_profiles.APPLICATION:
        # Only an application scan has crawl controls. They are stored clamped, with the defaults filled in, so the scan record says what really ran.
        crawl = {"crawl": scan_profiles.application_crawl_options(requested.model_dump(include={
            "max_depth", "max_urls", "concurrency", "per_domain_concurrency", "requests_per_second", "memory_budget_mb"}))}
    return {
        **profile.as_options(requested.max_pages),
        **crawl,
        "scan_consent_states": states,
        # The three per-state flags are only meaningful when consent-state testing is
        # on at all; an option set that says "don't test consent states, but do test
        # after accept" is contradictory, and resolving it here keeps that ambiguity
        # out of the scanner.
        "scan_before_consent": bool(requested.scan_before_consent),
        "scan_after_accept": bool(states and requested.scan_after_accept),
        "scan_after_reject": bool(states and requested.scan_after_reject),
    }


def _require_application_permission(user: CurrentUser) -> None:
    """Server-side authorization for the application profile.

    A service key has already been checked for `consent:scan:application` by the dependency
    (core/integration_auth.get_application_scan_caller); holding it is what stands in for an
    admin role, because a key has none. A signed-in person must be an administrator -- a token
    with no role is not one. Nothing in the request is consulted.
    """
    if user.key_name is None and user.role != "admin":
        raise ApplicationScanNotPermittedError(
            "Application scans have no fixed page limit and are restricted to organisation "
            "administrators and to service keys granted the consent:scan:application scope. "
            "Use POST /api/v1/ml-five-page-agent/scans/web for a standard scan."
        )


async def _submit_scan(
    profile_name: str,
    body: CreateScanRequest,
    response: Response,
    idempotency_key: str | None,
    user: CurrentUser,
    db: AsyncSession,
) -> CreateScanResponse:
    """Queue a scan under `profile_name`. Shared by every scan-creating endpoint.

    The profile is an argument chosen by WHICH ENDPOINT was called -- it is never read from the
    request body -- and the application profile is gated by the caller of this function before
    it gets here.
    """
    org_id = uuid.UUID(user.org_id)
    settings = get_settings()
    profile = scan_profiles.resolve_profile(profile_name, settings)

    if idempotency_key is not None:
        existing = await api_service.find_by_idempotency_key(db, org_id=org_id, key=idempotency_key)
        if existing is not None:
            existing_profile = scan_profiles.profile_for_scan_options(existing.scan_options, settings).name
            if existing_profile != profile.name:
                # The same key must not be able to turn a small scan into a large one (or the
                # reverse) by being replayed against the other endpoint.
                raise ScanConflictError(
                    f"This Idempotency-Key was already used for a {existing_profile} scan; it "
                    f"cannot be reused for a {profile.name} scan."
                )
            # 200, not 202: nothing was accepted for processing by THIS request.
            response.status_code = 200
            status = await api_service.get_status(db, existing)
            logger.info(
                "consent_agent.scan.idempotent_replay scan_id=%s org_id=%s key=%s",
                existing.id, org_id, idempotency_key,
            )
            stored = existing.scan_options or {}
            return CreateScanResponse(
                scan_id=existing.id, status=status["status"],
                message="Existing scan returned for this Idempotency-Key.",
                idempotent_replay=True, profile=existing_profile,
                max_pages=stored.get("max_pages"), max_seconds=stored.get("max_seconds"),
            )

    # Hourly quota, on top of the per-day ceiling scan_service already enforces. A
    # browser crawl plus an LLM call is expensive enough that an integrator looping on
    # this endpoint is a capacity problem long before the daily limit notices.
    # 0 = unlimited (the default): a burst queues and is worked through fairly rather than refused.
    if settings.consent_api_scans_per_hour:
        recent = await api_service.count_scans_since(
            db, org_id=org_id, since=datetime.now(UTC) - timedelta(hours=1)
        )
        if recent >= settings.consent_api_scans_per_hour:
            raise RateLimitExceededError(
                f"Scan quota reached ({settings.consent_api_scans_per_hour}/hour for this "
                "organisation). Retry later or contact support to raise the limit."
            )

    if body.webhook_url:
        # Checked before the scan is accepted, not at delivery time twenty minutes
        # later. Without a signing secret the delivery would be refused (an unsigned
        # webhook is one the receiver cannot authenticate), so accepting the scan would
        # mean promising a callback that is never coming.
        if not webhook_service.is_configured():
            raise WebhookNotConfiguredError(
                "Webhook callbacks are not available on this deployment: no signing "
                "secret is configured, and an unsigned callback cannot be "
                "authenticated by the receiver. Omit webhook_url and poll "
                "GET /scans/{scan_id}/status instead."
            )
        # Validated now so a bad target is a 4xx the caller can fix. Re-checked at
        # delivery time too, because DNS can be repointed in between.
        try:
            await webhook_service.validate_target(body.webhook_url)
        except ValueError as exc:
            raise ConsivaError(str(exc)) from exc

    try:
        callback_url, callback_secret_ciphertext = await agent_webhook_service.prepare_callback_override(
            body.callback_url, body.callback_secret
        )
    except ValueError as exc:
        raise InvalidUrlError(str(exc)) from exc

    options = _clamp_options(body, profile)

    # The existing service. It owns the authorization attestation, the per-day rate
    # limit, domain-verification policy, the SSRF check on the target URL, the audit
    # entry and the queue write -- none of which is reimplemented here.
    scan = await scan_service.request_scan(
        db, org_id=org_id, user_id=uuid.UUID(user.user_id),
        url=body.website_url, authorized=body.authorized,
        # This API queues ONE job that does the crawl and the analysis together, so
        # request_scan must not also queue its own crawl -- that ran the whole scan
        # twice on the first live call.
        enqueue_job=False,
        # The application profile also requires a DNS-verified domain, whatever the
        # deployment-wide verification flag says.
        profile=profile,
    )

    scan.idempotency_key = idempotency_key
    scan.webhook_url = body.webhook_url
    scan.agent_callback_url = callback_url
    scan.agent_callback_secret_ciphertext = callback_secret_ciphertext
    scan.scan_options = options
    # `auto_analyze` is what makes this one call instead of two: the worker reads it
    # after a successful crawl and enqueues the analysis itself. The console flow does
    # not set it and is unaffected.
    await queue.enqueue(
        db, org_id=org_id, job_type="mlfive_consent_api_chain",
        # `scan_profile` is read by the stale-job reaper only, to give an application scan the
        # longer lease its budget needs. The worker takes the profile from the scan row.
        payload={
            "scan_id": str(scan.id), "org_id": str(org_id), "user_id": str(user.user_id),
            "scan_profile": profile.name,
        },
    )
    await audit_service.record(
        db, org_id=org_id, actor_user_id=uuid.UUID(user.user_id),
        action="consent_api.scan.requested", entity_type="consent_scan", entity_id=scan.id,
        after={"profile": profile.name, "max_pages": options["max_pages"],
               "max_seconds": options["max_seconds"]},
    )
    await db.commit()

    logger.info(
        "consent_agent.scan.queued scan_id=%s org_id=%s user_id=%s url=%s profile=%s "
        "max_pages=%s max_seconds=%s webhook=%s",
        scan.id, org_id, user.user_id, body.website_url, profile.name,
        profile.page_cap_label if options["max_pages"] is None else options["max_pages"],
        options["max_seconds"], bool(body.webhook_url),
    )
    return CreateScanResponse(
        scan_id=scan.id, status="queued", message="Scan queued successfully",
        profile=profile.name, max_pages=options["max_pages"], max_seconds=options["max_seconds"],
    )


_SCAN_DESCRIPTION = (
    "Queues a scan and returns immediately with a `scan_id`. The browser crawl and "
    "the analysis both run in the background on the existing job worker -- this "
    "request never waits for them.\n\n"
    "Send an `Idempotency-Key` header to make retries safe: a repeat with the same "
    "key returns the original scan instead of paying for a second crawl.\n\n"
    "`authorized` must be true. It is an explicit attestation that you own or are "
    "permitted to scan the domain."
)


@router.post(
    "/scans/web",
    response_model=CreateScanResponse,
    status_code=202,
    summary="Start a web scan (maximum 5 pages)",
    description=(
        "Public website scan. The server limits it to `CONSENT_WEB_MAX_PAGES` unique pages "
        "(default 5, and never more; the scan report says when the limit was reached) whatever `scan_options.max_pages` says -- a request can only lower the "
        "limit.\n\n" + _SCAN_DESCRIPTION
    ),
)
async def create_web_scan(
    body: CreateScanRequest,
    response: Response,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key",
        description="Opaque caller-chosen string, unique per intended scan. Scoped to "
                    "your organisation.",
    ),
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> CreateScanResponse:
    return await _submit_scan(scan_profiles.WEB, body, response, idempotency_key, user, db)


@router.post(
    "/scans",
    response_model=CreateScanResponse,
    status_code=202,
    summary="Start a consent scan (web profile)",
    description=(
        "The original endpoint, kept for existing integrations. It is the WEB profile: the same "
        "as `POST /scans/web`, with the same page limit. It can never start an application "
        "scan.\n\n" + _SCAN_DESCRIPTION
    ),
)
async def create_scan(
    body: CreateScanRequest,
    response: Response,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key",
        description="Opaque caller-chosen string, unique per intended scan. Scoped to "
                    "your organisation.",
    ),
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> CreateScanResponse:
    return await _submit_scan(scan_profiles.WEB, body, response, idempotency_key, user, db)


@router.post(
    "/scans/application",
    response_model=CreateScanResponse,
    status_code=202,
    summary="Start an application scan (no fixed page-count cap)",
    description=(
        "Authorized application scan: no fixed page-count cap when `CONSENT_APP_MAX_PAGES` is 0, "
        "no crawl deadline when `CONSENT_APP_MAX_SECONDS` is 0 (the default); a fixed 24 hour "
        "ceiling still aborts a scan that is hung.\n\n"
        "Requires an organisation administrator, or a service key with the "
        "`consent:scan:application` scope, AND a domain that has passed DNS ownership "
        "verification. The target is still checked against the same SSRF rules as every scan, so "
        "private and loopback addresses are refused.\n\n" + _SCAN_DESCRIPTION
    ),
)
async def create_application_scan(
    body: CreateScanRequest,
    response: Response,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key",
        description="Opaque caller-chosen string, unique per intended scan. Scoped to "
                    "your organisation.",
    ),
    user: CurrentUser = Depends(get_application_scan_caller),
    db: AsyncSession = Depends(get_db),
) -> CreateScanResponse:
    _require_application_permission(user)
    return await _submit_scan(scan_profiles.APPLICATION, body, response, idempotency_key, user, db)


@router.get(
    "/scans",
    response_model=ScanListResponse,
    summary="List your scans",
    description=(
        "Recent scans for your organisation, newest first.\n\n"
        "Summary rows only -- no evidence or findings bodies. Fetch a scan by id for "
        "those. Filter with `status`, page with `limit`/`offset`."
    ),
)
async def list_scans(
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status: str | None = Query(
        default=None,
        description="Filter by the SCAN's stored state (pending, running, completed, "
                    "failed, cancelled).",
    ),
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ScanListResponse:
    rows, total = await api_service.list_scans(
        db, org_id=uuid.UUID(user.org_id), limit=limit, offset=offset, status=status
    )
    return ScanListResponse(scans=rows, total=total, limit=limit, offset=offset)


@router.get(
    "/scans/{scan_id}/status",
    response_model=ScanStatusResponse,
    summary="Poll scan status",
    description=(
        "Cheap to poll. `progress` is computed from completed pipeline stages, never "
        "from elapsed time, and reaches 100 only when the scan is in a terminal state.\n\n"
        "`status` is a single value derived from the platform's separate crawl and "
        "analysis states. A failed analysis still reports `completed` when the "
        "deterministic rules produced findings -- `error.recoverable` says so."
    ),
)
async def get_scan_status(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ScanStatusResponse:
    scan = await _load_scan(db, scan_id, user)
    return ScanStatusResponse(**await api_service.get_status(db, scan))


@router.get(
    "/scans/{scan_id}",
    response_model=ScanResultResponse,
    summary="Full scan result",
    description=(
        "Everything the pipeline produced: evidence, consent-state breakdown, findings, "
        "per-stage timings and real measured token usage. Poll `/status` until "
        "`completed` before calling this -- it is valid earlier but will be partial."
    ),
)
async def get_scan_result(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> ScanResultResponse:
    scan = await _load_scan(db, scan_id, user)
    return ScanResultResponse(**await api_service.get_result(db, scan))


@router.get(
    "/scans/{scan_id}/findings",
    response_model=FindingsResponse,
    summary="Findings only",
    description=(
        "The compliance findings, without the evidence payload.\n\n"
        "`confidence` is null unless the pipeline recorded one -- it is never filled "
        "in with a plausible default. `requires_human_review` is true on every "
        "high-severity finding regardless of what the model asked for."
    ),
)
async def get_scan_findings(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> FindingsResponse:
    scan = await _load_scan(db, scan_id, user)
    return FindingsResponse(**await api_service.get_findings(db, scan))


@router.get(
    "/scans/{scan_id}/summary",
    response_model=SummaryResponse,
    summary="Dashboard summary",
    description=(
        "Compact counts for a dashboard card.\n\n"
        "`consent_states_tested.accept`/`.reject` are true only when the control was "
        "actually operated -- an attempted click that failed reads false, because its "
        "observations do not establish the consent state they are named after."
    ),
)
async def get_scan_summary(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> SummaryResponse:
    scan = await _load_scan(db, scan_id, user)
    return SummaryResponse(**await api_service.get_summary(db, scan))


@router.post(
    "/scans/{scan_id}/cancel",
    response_model=CancelResponse,
    summary="Cancel a scan",
    description=(
        "Cancels a queued or running scan. Queued jobs are removed before they start.\n\n"
        "A crawl already in flight finishes its current page -- the browser runs in an "
        "isolated subprocess under its own time budget, and killing it mid-navigation "
        "is what leaves orphaned Chromium processes. Whatever evidence it collected is "
        "kept; no further analysis is queued."
    ),
)
async def cancel_scan(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
) -> CancelResponse:
    scan = await _load_scan(db, scan_id, user)
    if scan.status in ("completed", "failed", "cancelled"):
        raise ScanConflictError(
            f"Scan {scan_id} is already {scan.status} and cannot be cancelled."
        )

    removed = await queue.cancel_jobs_for_scan(db, scan_id=scan_id, org_id=uuid.UUID(user.org_id))
    await api_service.mark_cancelled(db, scan)
    await audit_service.record(
        db, org_id=uuid.UUID(user.org_id), actor_user_id=uuid.UUID(user.user_id),
        action="consent_api.scan.cancelled", entity_type="consent_scan", entity_id=scan.id,
    )
    await db.commit()

    logger.info(
        "consent_agent.scan.cancelled scan_id=%s org_id=%s jobs_removed=%s",
        scan_id, user.org_id, removed,
    )
    return CancelResponse(
        scan_id=scan.id, status="cancelled",
        message=(
            f"Scan cancelled; {removed} queued job(s) removed. Work already in flight "
            "finishes its current step and is then discarded."
        ),
    )


@router.get(
    "/scans/{scan_id}/assessment",
    response_model=AssessmentResponse,
    summary="Privacy Readiness Score and the 12 checks",
    description=(
        "The same score and checks the console shows (GET /api/v1/ml-five-page/scans/{scan_id}/assessment), served on the integration API so a website needs only this API for a scan. It is the same "
        "function, not a copy: one scan, one score, for every caller. Additive: no other route of this API changes. The PDF report stays at GET /api/v1/ml-five-page/scans/{scan_id}/report.pdf."
    ),
)
async def get_scan_assessment(
    scan_id: uuid.UUID,
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
):
    return await _console_assessment(scan_id=scan_id, user=user, db=db)      # the console's own handler, reused as it is and never duplicated


# ---- One door: the rest of what a scan screen and its PDF use, served here through the console's own handlers (never copied) -------------------------------------------------------------------
# Each route below calls the console handler of the same name, so the answer is identical to /api/v1/ml-five-page/scans/{scan_id}/<same path>. Read-only. The console routes are unchanged for a person's login
# token; they now also accept a service key holding `consent:scan` (the PDF's print page reads them with the caller's own token). Decisions that change a scan (analyze, report approval, finding review) stay on the console.

def _console_model(suffix: str):
    return next((r.response_model for r in _cs.router.routes if getattr(r, "path", "") == "/api/v1/ml-five-page/scans/{scan_id}/" + suffix and "GET" in r.methods), None)


@router.get("/scans/{scan_id}/stages", response_model=_console_model("stages"), summary="Stages of the scan and their status")
async def get_scan_stages(scan_id: uuid.UUID, user: CurrentUser = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_stages(scan_id=scan_id, user=user, db=db)


@router.get("/scans/{scan_id}/evidence", response_model=_console_model("evidence"), summary="Evidence collected by the scan")
async def get_scan_evidence(scan_id: uuid.UUID, user: CurrentUser = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_evidence(scan_id=scan_id, user=user, db=db)


@router.get("/scans/{scan_id}/policy-analysis", response_model=_console_model("policy-analysis"), summary="The reading of the privacy notice")
async def get_scan_policy_analysis(scan_id: uuid.UUID, user: CurrentUser = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_policy_analysis(scan_id=scan_id, user=user, db=db)


@router.get("/scans/{scan_id}/requirements", response_model=_console_model("requirements"), summary="DPDP requirements reading of the scan")
async def get_scan_requirements(
    scan_id: uuid.UUID,
    as_of: date | None = None,
    processes_children_data: bool | None = None,
    significant_data_fiduciary: bool | None = None,
    consent_manager: bool | None = None,
    erasure_class: bool | None = None,
    business_sector: str | None = Query(None, pattern="^(" + "|".join(k for k in SECTORS if k != "general") + ")$"),
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
):
    return await _cs.get_scan_requirements(scan_id=scan_id, as_of=as_of, processes_children_data=processes_children_data, significant_data_fiduciary=significant_data_fiduciary,
                                           consent_manager=consent_manager, erasure_class=erasure_class, business_sector=business_sector, user=user, db=db)


@router.get("/scans/{scan_id}/screenshot", response_model=_console_model("screenshot"), summary="Homepage screenshot")
async def get_scan_screenshot(scan_id: uuid.UUID, user: CurrentUser = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_screenshot(scan_id=scan_id, user=user, db=db)


@router.get("/scans/{scan_id}/audit", response_model=_console_model("audit"), summary="Audit trail of the scan")
async def get_scan_audit(scan_id: uuid.UUID, user: CurrentUser = Depends(get_caller), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_audit(scan_id=scan_id, user=user, db=db)


@router.get(
    "/scans/{scan_id}/report.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The PDF report for the scan."}},
    summary="The PDF report",
)
async def get_scan_report_pdf(
    scan_id: uuid.UUID,
    request: Request,
    variant: Literal["free", "full", "long", "summary"] = Query("summary", description="summary (default): the two-page report; long: the full evidence report; free: the two-page Free Scan report; full: the full report."),
    user: CurrentUser = Depends(get_caller),
    db: AsyncSession = Depends(get_db),
):
    return await _cs.get_scan_report_pdf(scan_id=scan_id, request=request, variant=variant, user=user, db=db)


# ---- One door, continued: the console's remaining functions, under /consent-agent, answered by the console's own handlers (never copied) --------------------------------------------------------
# Login token only, exactly as on the console. Same request and response bodies as the console route of the same name. `/usage/history` sits at /usage/history, not /scans/usage/history, so it cannot be
# read as a scan id.

@router.post("/scans/{scan_id}/analyze", response_model=_cs.AgentRunResponse, status_code=202, summary="Run the analysis of a scanned website")
async def analyze_scan(scan_id: uuid.UUID, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cs.analyze_scan(scan_id=scan_id, user=user, db=db)


@router.get("/scans/{scan_id}/usage", response_model=_cs.UsageResponse, summary="Model usage of one scan")
async def get_scan_usage(scan_id: uuid.UUID, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cs.get_scan_usage(scan_id=scan_id, user=user, db=db)


@router.get("/usage/history", response_model=list[_cs.UsageHistoryItem], summary="Model usage of the organisation's recent scans")
async def get_usage_history(limit: int = 30, offset: int = 0, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cs.get_usage_history(limit=limit, offset=offset, user=user, db=db)


@router.get("/scans/{scan_id}/url-inventory", response_model=_cs.UrlInventoryResponse, summary="Every URL the scan discovered and what became of it")
async def get_scan_url_inventory(
    scan_id: uuid.UUID,
    status: Literal["PENDING", "IN_PROGRESS", "COMPLETED", "FAILED", "PARTIALLY_SCANNED", "EXCLUDED"] | None = Query(default=None),
    http_status: int | None = Query(default=None, ge=100, le=599),
    source: str | None = Query(default=None, max_length=40, description="A discovery source: seed, link or sitemap."),
    depth: int | None = Query(default=None, ge=0, le=1000),
    q: str | None = Query(default=None, max_length=300, description="Part of the URL."),
    failure: str | None = Query(default=None, max_length=300, description="Part of the failure or exclusion reason."),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _cs.get_scan_url_inventory(scan_id=scan_id, status=status, http_status=http_status, source=source, depth=depth, q=q, failure=failure, limit=limit, offset=offset, user=user, db=db)


@router.post("/findings/{finding_id}/approve", response_model=_cf.FindingDecisionResponse, summary="Approve a finding")
async def approve_finding(finding_id: uuid.UUID, body: _cf.ReviewDecisionRequest, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cf.approve_finding(finding_id=finding_id, body=body, user=user, db=db)


@router.post("/findings/{finding_id}/reject", response_model=_cf.FindingDecisionResponse, summary="Reject a finding")
async def reject_finding(finding_id: uuid.UUID, body: _cf.RejectFindingRequest, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cf.reject_finding(finding_id=finding_id, body=body, user=user, db=db)


@router.post("/findings/{finding_id}/edit", response_model=_cf.FindingDecisionResponse, summary="Edit a finding")
async def edit_finding(finding_id: uuid.UUID, body: _cf.EditFindingRequest, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _cf.edit_finding(finding_id=finding_id, body=body, user=user, db=db)


@router.get("/websites/verification-token", response_model=_ws.VerificationTokenResponse, summary="The DNS record that proves you own a domain")
async def get_verification_token(domain: str = Query(..., description="Domain (or URL) to generate the ownership token for"), user: CurrentUser = Depends(get_current_user)):
    return await _ws.get_verification_token(domain=domain, user=user)


@router.post("/websites/verify", response_model=_ws.VerifyDomainResponse, summary="Verify ownership of a domain")
async def verify_domain(body: _ws.VerifyDomainRequest, user: CurrentUser = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _ws.verify_domain(body=body, user=user, db=db)

"""Breach Detection agent API -- /api/v1/breach-detection.

New routes only; no existing route changes. Two kinds of caller:

  * People (JWT, org from the verified token): sources, context form, canaries, rules,
    alerts, acknowledge, feedback, and "Open incident" which hands an alert to Agent 4.
  * Collectors (machine): POST /collectors/{source_id}/events with X-Org-Id and
    X-Collector-Token. The token is per source, shown once, stored only as a hash.
    This is the plan's fallback path ("collector writes straight to the agent's ingest
    API") until the Integration Hub's ingest endpoint exists.
"""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.breach.detection import handoff, normalise, operations, service, vocab
from app.agents.breach.detection.models import BdCanary, BdIncident, BdRuleSetting, BdSource
from app.agents.breach.detection.rules import RULES, RULES_BY_ID
from app.core.security import CurrentUser, get_current_user
from app.db.session import get_db, set_org_scope

router = APIRouter(prefix="/api/v1/breach-detection", tags=["breach-detection"])


def _org(user: CurrentUser) -> uuid.UUID:
    return uuid.UUID(user.org_id)


def _uid(user: CurrentUser) -> uuid.UUID:
    return uuid.UUID(user.user_id)


def _bad(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc).strip("'\""))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))


# ── Request models ───────────────────────────────────────────────────────────────

class SourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    source_kind: str
    delivery: str = "collector"


class SourceUpdate(BaseModel):
    audit_status: str | None = None
    audit_note: str | None = Field(default=None, max_length=2000)
    watched_objects: list[str] | None = None
    enabled: bool | None = None


class BatchIn(BaseModel):
    batch_id: str = Field(min_length=1, max_length=200)
    events: list[normalise.NormalisedEvent] = Field(default_factory=list)
    # 1-minute per user x object counts from the collector (feed the baselines).
    aggregates: list[operations.MinuteAggregate] = Field(default_factory=list, max_length=20_000)


class SaasBatchIn(BaseModel):
    batch_id: str = Field(min_length=1, max_length=200)
    records: list[dict] = Field(default_factory=list)


class ContextIn(BaseModel):
    service_accounts: list | None = None
    admin_users: list[str] | None = None
    scheduled_jobs: list[dict] | None = None
    maintenance_windows: list[dict] | None = None
    trusted_ip_prefixes: list[str] | None = None
    business_hours: dict | None = None
    escalation_chain: list[dict] | None = None
    ack_minutes: dict | None = None
    bulk_row_threshold: int | None = Field(default=None, ge=1)
    bulk_file_threshold: int | None = Field(default=None, ge=1)


class CanaryIn(BaseModel):
    kind: str
    identifier: str = Field(min_length=3, max_length=320)
    placed_in: str | None = Field(default=None, max_length=300)


class CanaryHitIn(BaseModel):
    channel: str = Field(min_length=2, max_length=40)
    detail: str = Field(min_length=1, max_length=2000)
    observed_at: datetime | None = None


class RuleUpdate(BaseModel):
    enabled: bool | None = None
    severity_override: str | None = None


class FeedbackIn(BaseModel):
    label: str
    reason: str = Field(min_length=3, max_length=2000)


# ── Responses ────────────────────────────────────────────────────────────────────

def _source_out(s: BdSource) -> dict:
    return {"id": str(s.id), "name": s.name, "source_kind": s.source_kind, "delivery": s.delivery,
            "audit_status": s.audit_status, "audit_note": s.audit_note,
            "watched_objects": s.watched_objects, "enabled": s.enabled,
            "has_token": bool(s.token_hash),
            "last_heartbeat_at": s.last_heartbeat_at.isoformat() if s.last_heartbeat_at else None}


def _iso(v):
    return v.isoformat() if v else None


def _alert_out(i: BdIncident) -> dict:
    return {"id": str(i.id), "reference": i.reference, "status": i.status, "severity": i.severity,
            "score": i.score, "title": i.title, "summary": i.summary, "summary_method": i.summary_method,
            "actor": i.actor_id, "objects": i.objects, "stages": i.stages,
            "pii_categories": i.pii_categories, "estimated_people": i.estimated_people,
            "first_event_at": _iso(i.first_event_at), "last_event_at": _iso(i.last_event_at),
            "acknowledged_at": _iso(i.acknowledged_at),
            "agent4_incident_id": str(i.agent4_incident_id) if i.agent4_incident_id else None,
            "opened_at": _iso(i.opened_at), "created_at": _iso(i.created_at)}


def _signal_out(s) -> dict:
    return {"id": str(s.id), "detector": s.detector, "rule_id": s.rule_id,
            "attack_technique": s.attack_technique, "severity": s.severity, "score": s.score,
            "stage": s.stage, "title": s.title, "reason": s.reason, "actor": s.actor_id,
            "object": s.object_ref, "suppressed": s.suppressed,
            "suppressed_reason": s.suppressed_reason, "occurred_at": _iso(s.occurred_at)}


# ── Sources ──────────────────────────────────────────────────────────────────────

@router.post("/sources", status_code=status.HTTP_201_CREATED)
async def register_source(payload: SourceIn, user: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> dict:
    try:
        src, token = await service.register_source(
            db, _org(user), name=payload.name, source_kind=payload.source_kind,
            delivery=payload.delivery, actor_user_id=_uid(user))
    except service.DetectionError as exc:
        raise _bad(exc) from exc
    await db.commit()
    out = _source_out(src)
    if token:
        out["collector_token"] = token      # shown once; only its hash is stored
        out["ingest_url"] = f"/api/v1/breach-detection/collectors/{src.id}/events"
        out["org_id"] = user.org_id
    return out


@router.get("/sources")
async def list_sources(user: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(BdSource).where(BdSource.org_id == _org(user))
                             .order_by(BdSource.name))).scalars().all()
    return [_source_out(s) for s in rows]


@router.patch("/sources/{source_id}")
async def update_source(source_id: uuid.UUID, payload: SourceUpdate,
                        user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict:
    try:
        src = await service.get_source(db, _org(user), source_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    if payload.audit_status is not None:
        if payload.audit_status not in ("on", "off", "partial", "unknown"):
            raise HTTPException(422, "audit_status must be on, off, partial or unknown")
        src.audit_status = payload.audit_status
    if payload.audit_note is not None:
        src.audit_note = payload.audit_note
    if payload.watched_objects is not None:
        src.watched_objects = payload.watched_objects
    if payload.enabled is not None:
        src.enabled = payload.enabled
    await db.commit()
    return _source_out(src)


@router.post("/sources/{source_id}/token")
async def rotate_token(source_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> dict:
    try:
        src = await service.get_source(db, _org(user), source_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    token = await service.rotate_token(db, src, _uid(user))
    await db.commit()
    return {"source_id": str(src.id), "collector_token": token}


@router.get("/sources/health")
async def source_health(user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> list[dict]:
    return await service.health(db, _org(user))


@router.post("/sources/health-check")
async def health_check(user: CurrentUser = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)) -> dict:
    """Raise a monitoring-gap alert for any source gone silent, and escalate alerts
    nobody acknowledged in time."""
    gaps = await service.raise_monitoring_gaps(db, _org(user))
    escalated = await service.escalation_sweep(db, _org(user))
    await db.commit()
    return {"gap_alerts": [_alert_out(i) for i in gaps], "escalated": escalated}


# ── Ingest ───────────────────────────────────────────────────────────────────────

async def _collector_scope(
    source_id: uuid.UUID,
    x_org_id: str = Header(...),
    x_collector_token: str = Header(...),
) -> tuple[uuid.UUID, str]:
    """Async on purpose: the org scope must be set in the request's own context, the same
    reason bind_request_scope is async. The token is checked against that org's source;
    a wrong org or token finds nothing."""
    try:
        org_id = uuid.UUID(x_org_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid collector credentials") from exc
    set_org_scope(org_id)
    return org_id, x_collector_token


@router.post("/collectors/{source_id}/events")
async def collector_ingest(source_id: uuid.UUID, payload: BatchIn,
                           scope: tuple = Depends(_collector_scope),
                           db: AsyncSession = Depends(get_db)) -> dict:
    org_id, token = scope
    src = await service.authenticate_collector(db, org_id, source_id, token)
    if src is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid collector credentials")
    try:
        result = await service.ingest(db, org_id, src, payload.batch_id, payload.events)
        if not result.get("duplicate") and payload.aggregates:
            result["aggregates_kept"] = await operations.ingest_aggregates(db, org_id, payload.aggregates)
    except service.DetectionError as exc:
        raise _bad(exc) from exc
    await db.commit()
    return result


@router.post("/sources/{source_id}/events")
async def direct_ingest(source_id: uuid.UUID, payload: BatchIn,
                        user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict:
    """Signed-in ingest of normalised events (for a pilot, a test, or a Hub connector)."""
    try:
        src = await service.get_source(db, _org(user), source_id)
        result = await service.ingest(db, _org(user), src, payload.batch_id, payload.events)
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return result


@router.post("/sources/{source_id}/saas-records")
async def saas_ingest(source_id: uuid.UUID, payload: SaasBatchIn,
                      user: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict:
    """Raw Google Workspace Admin Reports items or M365 Management Activity records,
    converted to the common event shape. Polling the vendor APIs is the Hub's job."""
    try:
        src = await service.get_source(db, _org(user), source_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    events: list[normalise.NormalisedEvent] = []
    skipped = 0
    for rec in payload.records:
        try:
            if src.source_kind == "gdrive":
                events.extend(normalise.from_google_workspace(rec))
            elif src.source_kind == "m365":
                ev = normalise.from_m365(rec)
                if ev:
                    events.append(ev)
                else:
                    skipped += 1
            else:
                raise HTTPException(422, "saas-records accepts gdrive or m365 sources only")
        except (ValueError, TypeError, KeyError):
            skipped += 1
    try:
        result = await service.ingest(db, _org(user), src, payload.batch_id, events)
    except service.DetectionError as exc:
        raise _bad(exc) from exc
    await db.commit()
    return {**result, "skipped_records": skipped}


# ── Context form ─────────────────────────────────────────────────────────────────

def _context_out(c) -> dict:
    return {"service_accounts": c.service_accounts, "admin_users": c.admin_users,
            "scheduled_jobs": c.scheduled_jobs, "maintenance_windows": c.maintenance_windows,
            "trusted_ip_prefixes": c.trusted_ip_prefixes, "business_hours": c.business_hours,
            "escalation_chain": c.escalation_chain, "ack_minutes": c.ack_minutes,
            "bulk_row_threshold": c.bulk_row_threshold, "bulk_file_threshold": c.bulk_file_threshold}


@router.get("/context")
async def get_context(user: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict:
    return _context_out(await service.get_context(db, _org(user)))


@router.put("/context")
async def put_context(payload: ContextIn, user: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict:
    values = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "admin_users" in values:
        values["admin_users"] = [str(a).lower() for a in values["admin_users"]]
    ctx = await service.save_context(db, _org(user), values, _uid(user))
    await db.commit()
    return _context_out(ctx)


# ── Canaries ─────────────────────────────────────────────────────────────────────

def _canary_out(c: BdCanary) -> dict:
    return {"id": str(c.id), "kind": c.kind, "identifier": c.identifier, "placed_in": c.placed_in,
            "active": c.active, "last_verified_at": _iso(c.last_verified_at),
            "last_hit_at": _iso(c.last_hit_at)}


@router.post("/canaries", status_code=status.HTTP_201_CREATED)
async def add_canary(payload: CanaryIn, user: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> dict:
    try:
        c = await service.add_canary(db, _org(user), payload.kind, payload.identifier,
                                     payload.placed_in, _uid(user))
    except service.DetectionError as exc:
        raise _bad(exc) from exc
    await db.commit()
    return _canary_out(c)


@router.get("/canaries")
async def list_canaries(user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> list[dict]:
    rows = (await db.execute(select(BdCanary).where(BdCanary.org_id == _org(user))
                             .order_by(BdCanary.created_at))).scalars().all()
    return [_canary_out(c) for c in rows]


async def _canary(db, org_id, canary_id) -> BdCanary:
    c = (await db.execute(select(BdCanary).where(BdCanary.org_id == org_id,
                                                 BdCanary.id == canary_id))).scalar_one_or_none()
    if c is None:
        raise HTTPException(404, "canary not found")
    return c


@router.post("/canaries/{canary_id}/verify")
async def verify_canary(canary_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict:
    """A person confirms the canary is in place where the client said."""
    from datetime import UTC
    c = await _canary(db, _org(user), canary_id)
    c.last_verified_at = datetime.now(UTC)
    await db.commit()
    return _canary_out(c)


@router.post("/canaries/{canary_id}/hit")
async def canary_hit(canary_id: uuid.UUID, payload: CanaryHitIn,
                     user: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> dict:
    """Mail or a call reached a canary contact."""
    c = await _canary(db, _org(user), canary_id)
    alerts = await service.canary_contacted(db, c, channel=payload.channel, detail=payload.detail,
                                            observed_at=payload.observed_at)
    await db.commit()
    return {"canary": _canary_out(c), "alerts": [_alert_out(i) for i in alerts]}


# ── Rules ────────────────────────────────────────────────────────────────────────

@router.get("/rules")
async def list_rules(user: CurrentUser = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)) -> list[dict]:
    settings = {s.rule_id: s for s in (await db.execute(select(BdRuleSetting).where(
        BdRuleSetting.org_id == _org(user)))).scalars()}
    out = []
    for r in RULES:
        s = settings.get(r.rule_id)
        out.append({"rule_id": r.rule_id, "title": r.title, "default_severity": r.severity,
                    "severity": (s.severity_override if s and s.severity_override else r.severity),
                    "attack_technique": r.attack, "stage": r.stage, "sources": r.sources,
                    "enabled": s.enabled if s else True})
    return out


@router.patch("/rules/{rule_id}")
async def update_rule(rule_id: str, payload: RuleUpdate, user: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> dict:
    if rule_id not in RULES_BY_ID:
        raise HTTPException(404, "rule not found")
    if payload.severity_override and payload.severity_override not in vocab.SEVERITIES:
        raise HTTPException(422, f"severity_override must be one of {list(vocab.SEVERITIES)}")
    s = await db.get(BdRuleSetting, (_org(user), rule_id))
    if s is None:
        s = BdRuleSetting(org_id=_org(user), rule_id=rule_id, enabled=True)
        db.add(s)
    if payload.enabled is not None:
        s.enabled = payload.enabled
    if payload.severity_override is not None:
        s.severity_override = payload.severity_override or None
    s.updated_by_user_id = _uid(user)
    await db.commit()
    return {"rule_id": rule_id, "enabled": s.enabled, "severity_override": s.severity_override}


# ── Alerts ───────────────────────────────────────────────────────────────────────

@router.get("/alerts")
async def list_alerts(status_filter: str | None = None, limit: int = 50,
                      user: CurrentUser = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)) -> list[dict]:
    q = select(BdIncident).where(BdIncident.org_id == _org(user))
    if status_filter:
        q = q.where(BdIncident.status == status_filter)
    q = q.order_by(BdIncident.last_event_at.desc()).limit(max(1, min(limit, 200)))
    return [_alert_out(i) for i in (await db.execute(q)).scalars().all()]


@router.get("/alerts/{alert_id}")
async def get_alert(alert_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> dict:
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    return {**_alert_out(inc), "signals": [_signal_out(s) for s in await service.incident_signals(db, inc)]}


@router.post("/alerts/{alert_id}/ack")
async def ack_alert(alert_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)) -> dict:
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    await service.acknowledge(db, inc, _uid(user))
    await db.commit()
    return _alert_out(inc)


@router.post("/alerts/{alert_id}/open-incident")
async def open_incident(alert_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)) -> dict:
    """The person-confirmed hand-off to Agent 4. Idempotent: clicking twice returns the
    same Agent 4 incident."""
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
        result = await handoff.open_in_agent4(db, inc, _uid(user))
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return {**_alert_out(inc), **result}


@router.post("/alerts/{alert_id}/feedback")
async def alert_feedback(alert_id: uuid.UUID, payload: FeedbackIn,
                         user: CurrentUser = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)) -> dict:
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
        await service.add_feedback(db, inc, payload.label, payload.reason, _uid(user))
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return _alert_out(inc)


# ── Collector: heartbeat, snapshots, evidence pull ───────────────────────────────

async def _collector(db: AsyncSession, scope: tuple, source_id: uuid.UUID) -> tuple[uuid.UUID, BdSource]:
    org_id, token = scope
    src = await service.authenticate_collector(db, org_id, source_id, token)
    if src is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid collector credentials")
    return org_id, src


@router.post("/collectors/{source_id}/heartbeat")
async def collector_heartbeat(source_id: uuid.UUID, payload: operations.Heartbeat,
                              scope: tuple = Depends(_collector_scope),
                              db: AsyncSession = Depends(get_db)) -> dict:
    """Every minute: the collector reports its audit status and gets back any open
    evidence requests. Also runs the gap check and escalation for the tenant."""
    org_id, src = await _collector(db, scope, source_id)
    result = await operations.heartbeat(db, org_id, src, payload)
    await db.commit()
    return result


@router.post("/collectors/{source_id}/snapshots")
async def collector_snapshot(source_id: uuid.UUID, payload: operations.Snapshot,
                             scope: tuple = Depends(_collector_scope),
                             db: AsyncSession = Depends(get_db)) -> dict:
    """Snapshot monitor (every 15 min): catalog stats and schema hashes, no row data."""
    org_id, src = await _collector(db, scope, source_id)
    result = await operations.ingest_snapshot(db, org_id, src, payload)
    await db.commit()
    return result


@router.get("/collectors/{source_id}/evidence-requests")
async def collector_evidence_requests(source_id: uuid.UUID, scope: tuple = Depends(_collector_scope),
                                      db: AsyncSession = Depends(get_db)) -> list[dict]:
    org_id, src = await _collector(db, scope, source_id)
    return await operations.pending_evidence(db, org_id, src.id)


class EvidenceLinesIn(BaseModel):
    lines: list[str] = Field(default_factory=list, max_length=operations.MAX_EVIDENCE_LINES)
    error: str | None = Field(default=None, max_length=2000)


@router.post("/collectors/{source_id}/evidence-requests/{request_id}")
async def collector_fulfil_evidence(source_id: uuid.UUID, request_id: uuid.UUID, payload: EvidenceLinesIn,
                                    scope: tuple = Depends(_collector_scope),
                                    db: AsyncSession = Depends(get_db)) -> dict:
    org_id, src = await _collector(db, scope, source_id)
    try:
        req = await operations.fulfil_evidence(db, org_id, src.id, request_id, payload.lines, payload.error)
        attached = await handoff.attach_if_opened(db, req)
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return {**operations.evidence_out(req), "attached_to_agent4": attached}


# ── People: readiness, evidence requests, AI summary ─────────────────────────────

@router.get("/sources/readiness")
async def sources_readiness(user: CurrentUser = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)) -> list[dict]:
    """The onboarding checklist and the "what we can see" page: per source, audit
    on/off/partial with the exact fix steps."""
    rows = (await db.execute(select(BdSource).where(BdSource.org_id == _org(user))
                             .order_by(BdSource.name))).scalars().all()
    return [operations.readiness(s) for s in rows]


class EvidenceRequestIn(BaseModel):
    source_id: uuid.UUID
    window_start: datetime | None = None
    window_end: datetime | None = None


@router.post("/alerts/{alert_id}/evidence-requests", status_code=status.HTTP_201_CREATED)
async def create_evidence_request(alert_id: uuid.UUID, payload: EvidenceRequestIn,
                                  user: CurrentUser = Depends(get_current_user),
                                  db: AsyncSession = Depends(get_db)) -> dict:
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
        req = await operations.request_evidence(db, inc, payload.source_id, _uid(user),
                                                window_start=payload.window_start,
                                                window_end=payload.window_end)
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return operations.evidence_out(req)


@router.get("/alerts/{alert_id}/evidence-requests")
async def list_evidence_requests(alert_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)) -> list[dict]:
    from app.agents.breach.detection.models import BdEvidenceRequest
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
    except LookupError as exc:
        raise _bad(exc) from exc
    rows = (await db.execute(select(BdEvidenceRequest).where(
        BdEvidenceRequest.org_id == inc.org_id, BdEvidenceRequest.incident_id == inc.id)
        .order_by(BdEvidenceRequest.requested_at))).scalars().all()
    return [operations.evidence_out(r, with_lines=True) for r in rows]


@router.post("/alerts/{alert_id}/summarise")
async def summarise_alert(alert_id: uuid.UUID, user: CurrentUser = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)) -> dict:
    """Optional plain-language AI summary. Off unless BREACH_DETECTION_LLM_SUMMARY=1."""
    try:
        inc = await service.get_incident(db, _org(user), alert_id)
        await operations.llm_summarise(db, inc)
    except (LookupError, service.DetectionError) as exc:
        raise _bad(exc) from exc
    await db.commit()
    return _alert_out(inc)

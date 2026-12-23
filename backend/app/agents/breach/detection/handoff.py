"""Hand an alert to Agent 4 (Breach Response), only when a person clicks "Open incident".

Uses Agent 4's own service functions exactly as its POST /api/v1/incidents route does,
so Agent 4's rules (classification, the status machine, evidence redaction, audit) all
apply unchanged. No Agent 4 code is modified.

This is what closes two Agent 4 gaps from the A-to-Z review:
  * gap #3  -- a detected incident carries the REAL first-event time (occurred_at) and
              detection time (detected_at), not "now" from the UI form.
  * gap #10 -- intake is no longer manual-only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.breach.schemas import incident as a4
from app.agents.breach.services import incident_service, investigation_service
from app.agents.breach.detection import service, vocab
from sqlalchemy import select

from app.agents.breach.detection.models import BdEvidenceRequest, BdIncident
from app.services import audit_service

_SEVERITY_TO_A4 = {"low": "low", "medium": "medium", "high": "high", "critical": "critical"}


def _a4_source(signals) -> str:
    kinds = {(s.inputs or {}).get("source_kind") for s in signals}
    if kinds & {"postgres", "sqlserver", "mysql", "rds", "azure_sql", "cloud_sql", "hims"}:
        return a4.SOURCE_DATABASE_MONITORING
    if any(s.rule_id in ("R07", "B01") for s in signals):
        return a4.SOURCE_ACCESS_ANOMALY
    return a4.SOURCE_INTEGRATION


def _system_kind(source_kind: str | None) -> str:
    if source_kind in ("gdrive", "m365", "salesforce", "crm"):
        return a4.SYS_CLOUD_SERVICE
    if source_kind == "s3":
        return a4.SYS_STORAGE
    return a4.SYS_DATABASE


async def open_in_agent4(db: AsyncSession, inc: BdIncident, actor_user_id: uuid.UUID) -> dict:
    if inc.status == "opened_in_agent4" and inc.agent4_incident_id:
        return {"agent4_incident_id": str(inc.agent4_incident_id), "is_new": False}
    if inc.status in ("false_positive", "dismissed"):
        raise service.DetectionError("this alert was marked not a breach; reopen it before handing it over")

    signals = [s for s in await service.incident_signals(db, inc) if not s.suppressed]
    if not signals:
        raise service.DetectionError("this alert has no signals to hand over")
    now = datetime.now(UTC)
    description = inc.summary if len(inc.summary) >= 10 else inc.summary + " (detection alert)"

    case, is_new = await incident_service.create_incident(
        db, org_id=inc.org_id, title=inc.title[:300], description=description[:20_000],
        source=_a4_source(signals), detected_at=inc.created_at or now,
        occurred_at=inc.first_event_at, reported_by=f"Consiva Breach Detection ({inc.reference})",
        initial_severity=_SEVERITY_TO_A4.get(inc.severity),
        # One Agent 4 incident per detection alert, however many times it is clicked.
        idempotency_key=f"bd:{inc.id}", created_by_user_id=actor_user_id,
    )
    if is_new:
        await incident_service.classify_incident(db, case, actor_user_id=actor_user_id)
        await incident_service.transition(db, case, a4.VALIDATING, actor_user_id=actor_user_id,
                                          audit_action=a4.AUDIT_VALIDATED)

        # Evidence: one row per signal (Agent 4 redacts secrets on the way in).
        for s in signals[:100]:
            kind = a4.EV_ACCESS_LOG if s.rule_id in ("R07", "B01") else (
                a4.EV_SYSTEM_ALERT if s.detector in ("canary", "health") else a4.EV_DATABASE_EVENT)
            await investigation_service.add_evidence(
                db, case, kind=kind, source_system=(s.inputs or {}).get("source") or "breach_detection",
                summary=f"[{s.rule_id or s.detector}] {s.reason}"[:2000],
                detail={"rule_id": s.rule_id, "attack_technique": s.attack_technique, "score": s.score,
                        "severity": s.severity, "actor": s.actor_id, "object": s.object_ref,
                        "event_ref": s.event_ref, "inputs": s.inputs, "detection_alert": inc.reference},
                observed_at=s.occurred_at, actor_user_id=actor_user_id,
            )

        # Affected systems: each source the signals came from. Agent 4 links a name that
        # matches a ROPA data source and derives the data categories from ROPA itself.
        sources: dict[str, str | None] = {}
        for s in signals:
            name = (s.inputs or {}).get("source")
            if name:
                sources[name] = (s.inputs or {}).get("source_kind")
        for name, kind in sources.items():
            objs = sorted({s.object_ref for s in signals
                           if (s.inputs or {}).get("source") == name and s.object_ref})
            await investigation_service.record_affected_system(
                db, case, system_name=name, system_kind=_system_kind(kind),
                component=", ".join(objs)[:200] or None, confidence=a4.POSSIBLE,
                notes=f"from detection alert {inc.reference}", actor_user_id=actor_user_id,
            )

        # Raw log lines already pulled for this alert go across as evidence too.
        for req in (await db.execute(select(BdEvidenceRequest).where(
                BdEvidenceRequest.org_id == inc.org_id, BdEvidenceRequest.incident_id == inc.id,
                BdEvidenceRequest.status == "fulfilled"))).scalars():
            await attach_evidence(db, case, inc, req, actor_user_id)

    inc.status = "opened_in_agent4"
    inc.agent4_incident_id = case.id
    inc.opened_by_user_id = actor_user_id
    inc.opened_at = now
    if inc.acknowledged_at is None:
        inc.acknowledged_at = now
        inc.acknowledged_by_user_id = actor_user_id
    await audit_service.record(db, org_id=inc.org_id, actor_user_id=actor_user_id,
                               action="bd_incident.opened_in_agent4", entity_type=vocab.AUDIT_ENTITY,
                               entity_id=inc.id, after={"agent4_incident_id": str(case.id),
                                                        "reference": case.reference})
    return {"agent4_incident_id": str(case.id), "agent4_reference": case.reference, "is_new": is_new}


async def attach_evidence(db: AsyncSession, case, inc: BdIncident, req: BdEvidenceRequest,
                          actor_user_id: uuid.UUID | None) -> None:
    """File one fulfilled evidence pull on the Agent 4 incident (Agent 4 redacts again)."""
    await investigation_service.add_evidence(
        db, case, kind=a4.EV_SECURITY_LOG, source_system="breach_detection collector",
        summary=(f"{req.line_count} raw log lines for {req.actor_id or 'any user'} on "
                 f"{req.object_ref or 'any object'}, {req.window_start:%Y-%m-%d %H:%M} to "
                 f"{req.window_end:%H:%M} UTC (detection alert {inc.reference})")[:2000],
        detail={"lines": req.lines[:2000], "line_count": req.line_count,
                "truncated": req.line_count > 2000, "evidence_request_id": str(req.id)},
        observed_at=req.window_end, actor_user_id=actor_user_id,
    )


async def attach_if_opened(db: AsyncSession, req: BdEvidenceRequest) -> bool:
    """Evidence that arrives after the hand-off is attached to the Agent 4 incident."""
    inc = await db.get(BdIncident, req.incident_id)
    if inc is None or not inc.agent4_incident_id or req.status != "fulfilled":
        return False
    case = await incident_service.get_incident_or_raise(db, inc.agent4_incident_id, inc.org_id)
    await attach_evidence(db, case, inc, req, None)
    return True

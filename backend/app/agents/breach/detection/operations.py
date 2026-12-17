"""Collector-side operations of the Breach Detection part of the Breach agent:

  * 1-minute aggregates from the collector, folded into hourly bd_aggregates
  * heartbeat with the collector's own audit-readiness report, plus fix steps
  * snapshot monitor (fallback for clients without auditing): catalog stats and
    schema diffs catch mass deletes, dropped tables and ransomware-style rewrites.
    It cannot see data theft, and every result says so.
  * on-demand evidence pull: raw log lines for ONE user/object/window, after an alert
  * automatic sweeps: every heartbeat runs the monitoring-gap check and escalation,
    so no worker or scheduler change is needed while collectors are connected.
  * optional LLM summary of an alert (off unless BREACH_DETECTION_LLM_SUMMARY=1). The
    LLM only writes words; it never decides severity, status or anything else.
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.breach.detection import inventory as inv_mod
from app.agents.breach.detection import scoring, service, vocab
from app.agents.breach.detection.models import (
    BdAggregate,
    BdBaseline,
    BdEvidenceRequest,
    BdIncident,
    BdSignal,
    BdSource,
)
from app.agents.breach.services.investigation_service import redact_text
from app.services import audit_service

logger = logging.getLogger(__name__)


# ── 1-minute aggregates ──────────────────────────────────────────────────────────

class MinuteAggregate(BaseModel):
    actor_id: str = Field(min_length=1, max_length=320)
    object_ref: str = Field(min_length=1, max_length=500)
    minute: datetime
    events: int = Field(default=0, ge=0)
    rows: int = Field(default=0, ge=0)
    files: int = Field(default=0, ge=0)
    query_shapes: list[str] = Field(default_factory=list, max_length=50)


async def ingest_aggregates(db: AsyncSession, org_id: uuid.UUID, aggs: list[MinuteAggregate]) -> int:
    """Fold per-minute counts into the hourly table the baselines read. Only objects
    that hold personal data are kept, as the plan requires."""
    inventory = await inv_mod.load(db, org_id)
    kept = 0
    for a in aggs:
        if not inventory.categories_for("table", a.object_ref):
            continue
        minute = a.minute if a.minute.tzinfo else a.minute.replace(tzinfo=UTC)
        hour = minute.replace(minute=0, second=0, microsecond=0)
        actor = a.actor_id.lower()
        row = await db.get(BdAggregate, (org_id, actor, a.object_ref, hour))
        if row is None:
            row = BdAggregate(org_id=org_id, actor_id=actor, object_ref=a.object_ref, hour_start=hour,
                              events=0, rows_read=0, files_read=0, query_shapes=[])
            db.add(row)
        row.events = (row.events or 0) + a.events
        row.rows_read = (row.rows_read or 0) + a.rows
        row.files_read = (row.files_read or 0) + a.files
        shapes = list(row.query_shapes or [])
        for s in a.query_shapes:
            if s not in shapes:
                shapes.append(s)
        row.query_shapes = shapes[-200:]
        if await db.get(BdBaseline, (org_id, actor, a.object_ref)) is None:
            db.add(BdBaseline(org_id=org_id, actor_id=actor, object_ref=a.object_ref, features={},
                              first_seen_at=minute))
        kept += 1
    return kept


# ── Heartbeat and audit readiness ────────────────────────────────────────────────

FIX_STEPS: dict[str, list[str]] = {
    "postgres": [
        "Install pgaudit and add it to shared_preload_libraries, then restart Postgres.",
        "CREATE EXTENSION pgaudit; in each watched database.",
        "Set pgaudit.log = 'read, write, ddl, role' and pgaudit.log_relation = on.",
        "Limit it to PII tables with an audit role: CREATE ROLE consiva_auditor; "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON <pii tables> TO consiva_auditor; "
        "SET pgaudit.role = 'consiva_auditor'.",
        "Enable pg_stat_statements so row counts are available.",
        "Point the collector at the Postgres log directory (log_destination = 'csvlog').",
    ],
    "sqlserver": [
        "CREATE SERVER AUDIT ConsivaAudit TO FILE (FILEPATH = '<dir>'); ALTER SERVER AUDIT ConsivaAudit WITH (STATE = ON);",
        "CREATE DATABASE AUDIT SPECIFICATION on each PII table for SELECT, INSERT, UPDATE, DELETE, "
        "plus SCHEMA_OBJECT_PERMISSION_CHANGE_GROUP and DATABASE_ROLE_MEMBER_CHANGE_GROUP.",
        "Give the collector read access to the audit file directory and VIEW SERVER STATE for DMVs.",
    ],
    "mysql": [
        "Install the audit plugin for your edition (MySQL Enterprise Audit, Percona audit_log, or MariaDB server_audit).",
        "Set JSON format and log CONNECT and QUERY events, filtered to PII tables where the plugin allows.",
        "Give the collector read access to the audit log file.",
    ],
    "rds": ["Turn on Database Activity Streams for the cluster (extra AWS cost).",
            "Grant the collector read access to the Kinesis stream and its KMS key."],
    "azure_sql": ["Enable Azure SQL Auditing to an Event Hub.", "Give the collector a listen policy on that Event Hub."],
    "cloud_sql": ["Enable Cloud SQL data-access audit logs (and pgaudit for Postgres).",
                  "Route them to a Pub/Sub sink the collector subscribes to."],
    "gdrive": ["A Workspace super admin grants the read-only Admin SDK Reports scope "
               "(admin.reports.audit.readonly) to the Consiva connector."],
    "m365": ["Turn on unified audit logging in Microsoft Purview.",
             "Admin-consent the Office 365 Management APIs ActivityFeed.Read permission."],
    "salesforce": ["Login history and setup audit trail are free; buy Event Monitoring to see exports and API pulls."],
    "crm": ["Enable the vendor's audit log API (often a top-tier plan) and create a read-only API user."],
    "s3": ["Turn on CloudTrail data events (read and write) for the buckets that hold personal data."],
    "hims": ["Use the database collector on the HIMS database, or ask the vendor for its access-log export."],
    "other": ["Send normalised events to the ingest API."],
}


def readiness(src: BdSource) -> dict:
    status = src.audit_status
    steps = [] if status == "on" else FIX_STEPS.get(src.source_kind, FIX_STEPS["other"])
    return {"source_id": str(src.id), "name": src.name, "audit_status": status,
            "audit_note": src.audit_note, "fix_steps": steps,
            "snapshot_only": status == "off",
            **service.can_see(src.source_kind, status)}


class Heartbeat(BaseModel):
    audit_status: str = "unknown"
    audit_note: str | None = Field(default=None, max_length=2000)
    watched_objects: list[str] = Field(default_factory=list, max_length=5000)
    collector_version: str | None = Field(default=None, max_length=50)


async def heartbeat(db: AsyncSession, org_id: uuid.UUID, src: BdSource, hb: Heartbeat) -> dict:
    moment = datetime.now(UTC)
    before = src.audit_status
    if hb.audit_status in ("on", "off", "partial", "unknown"):
        src.audit_status = hb.audit_status
    if hb.audit_note is not None:
        src.audit_note = hb.audit_note
    if hb.watched_objects:
        src.watched_objects = hb.watched_objects
    src.last_heartbeat_at = moment
    alerts: list[BdIncident] = []
    # Auditing that WAS on and now is not is a signal in its own right.
    if before == "on" and src.audit_status in ("off", "partial"):
        sig = BdSignal(org_id=org_id, detector="health", rule_id="R17", attack_technique="T1562",
                       severity="high", score=60.0, stage=vocab.STAGE_IMPACT,
                       title="Auditing switched off or log cleared",
                       reason=f"collector reports auditing on {src.name} changed from on to {src.audit_status}",
                       actor_id=f"source:{src.name}", object_ref=src.name, occurred_at=moment)
        db.add(sig)
        await db.flush()
        alerts += await service.correlate(db, org_id, [sig], now=moment)
    sweep = await auto_sweep(db, org_id, now=moment)
    pending = await pending_evidence(db, org_id, src.id)
    return {"ok": True, "readiness": readiness(src), "alerts": [str(a.id) for a in alerts],
            "evidence_requests": pending, **sweep}


async def auto_sweep(db: AsyncSession, org_id: uuid.UUID, *, now: datetime | None = None) -> dict:
    """Gap check, escalation and expiry of stale evidence requests. Runs on every
    collector heartbeat, so a tenant with any live collector is checked every minute."""
    moment = now or datetime.now(UTC)
    gaps = await service.raise_monitoring_gaps(db, org_id, now=moment)
    escalated = await service.escalation_sweep(db, org_id, now=moment)
    stale = (await db.execute(select(BdEvidenceRequest).where(
        BdEvidenceRequest.org_id == org_id, BdEvidenceRequest.status == "pending",
        BdEvidenceRequest.requested_at < moment - timedelta(hours=24)))).scalars().all()
    for r in stale:
        r.status = "expired"
    return {"gap_alerts": len(gaps), "escalated": escalated, "expired_evidence_requests": len(stale)}


# ── Snapshot monitor ─────────────────────────────────────────────────────────────

class TableStat(BaseModel):
    row_count: int | None = Field(default=None, ge=0)
    size_bytes: int | None = Field(default=None, ge=0)
    columns_hash: str | None = Field(default=None, max_length=128)
    # Share of sampled values that look like ciphertext (high entropy, no structure),
    # worked out by the collector. Raw values never leave the client.
    high_entropy_ratio: float | None = Field(default=None, ge=0, le=1)


class Snapshot(BaseModel):
    taken_at: datetime
    tables: dict[str, TableStat] = Field(default_factory=dict, max_length=20_000)


SNAPSHOT_KEY = "*snapshot*"
ROW_DROP_RATIO = 0.2          # 20%+ fewer rows since the last snapshot
ENTROPY_JUMP = 0.5            # half the sample suddenly looks encrypted


def diff_snapshots(prev: dict, cur: dict) -> list[tuple[str, str, str, str]]:
    """Pure: (rule_id, severity, table, reason) for each finding between two snapshots
    shaped {table: {row_count, size_bytes, columns_hash, high_entropy_ratio}}."""
    out = []
    for table, p in prev.items():
        c = cur.get(table)
        if c is None:
            out.append(("S01", "high", table, f"table {table} disappeared since the last snapshot (dropped?)"))
            continue
        pr, cr = p.get("row_count"), c.get("row_count")
        if pr and cr is not None and pr >= 100 and (pr - cr) / pr >= ROW_DROP_RATIO:
            out.append(("S02", "high", table, f"{table} lost {pr - cr} of {pr} rows since the last snapshot"))
        if p.get("columns_hash") and c.get("columns_hash") and p["columns_hash"] != c["columns_hash"]:
            out.append(("S03", "medium", table, f"the column layout of {table} changed"))
        pe, ce = p.get("high_entropy_ratio") or 0.0, c.get("high_entropy_ratio")
        if ce is not None and ce - pe >= ENTROPY_JUMP:
            out.append(("S04", "critical", table,
                        f"{int(ce * 100)}% of sampled values in {table} now look encrypted (was {int(pe * 100)}%)"))
    return out


async def ingest_snapshot(db: AsyncSession, org_id: uuid.UUID, src: BdSource, snap: Snapshot) -> dict:
    inventory = await inv_mod.load(db, org_id)
    key = f"{SNAPSHOT_KEY}:{src.id}"
    row = await db.get(BdBaseline, (org_id, key, key))
    cur = {t: s.model_dump() for t, s in snap.tables.items()}
    prev = dict((row.features or {}).get("tables", {})) if row else {}
    first = row is None
    findings = diff_snapshots(prev, cur)
    taken = snap.taken_at if snap.taken_at.tzinfo else snap.taken_at.replace(tzinfo=UTC)
    if row is None:
        db.add(BdBaseline(org_id=org_id, actor_id=key, object_ref=key,
                          features={"tables": cur, "taken_at": taken.isoformat()}, first_seen_at=taken))
    else:
        row.features = {"tables": cur, "taken_at": taken.isoformat()}
        row.updated_at = datetime.now(UTC)

    titles = {"S01": "Table dropped (snapshot)", "S02": "Mass row loss (snapshot)",
              "S03": "Schema changed (snapshot)", "S04": "Ransomware-style rewrite (snapshot)"}
    signals = []
    for rule_id, severity, table, reason in findings:
        cats = inventory.categories_for("table", table)
        if not cats and rule_id != "S04":
            continue           # only personal-data tables matter; encryption matters anywhere
        sens = inv_mod.sensitivity(cats)
        people = (prev.get(table) or {}).get("row_count")
        score = 100.0 if rule_id == "S04" else scoring.signal_score(scoring.STRENGTH[severity], sens, people)
        sig = BdSignal(org_id=org_id, detector="snapshot", rule_id=rule_id, attack_technique=(
            "T1486" if rule_id == "S04" else "T1485"), severity=severity, score=score,
            stage=vocab.STAGE_IMPACT, title=titles[rule_id],
            reason=reason + " (snapshot monitor: cannot see reads or theft)",
            actor_id=f"source:{src.name}", object_ref=table,
            inputs={"pii_categories": cats, "sensitivity": sens, "people_estimate": people,
                    "source": src.name, "source_kind": src.source_kind},
            occurred_at=taken)
        db.add(sig)
        signals.append(sig)
    await db.flush()
    alerts = await service.correlate(db, org_id, signals, now=datetime.now(UTC)) if signals else []
    src.last_heartbeat_at = datetime.now(UTC)
    return {"tables": len(cur), "findings": len(signals), "first_snapshot": first,
            "alerts": [{"id": str(a.id), "reference": a.reference, "severity": a.severity} for a in alerts],
            "note": "snapshot mode sees deletes, drops and encryption only; it cannot see data theft"}


# ── Evidence pull ────────────────────────────────────────────────────────────────

async def request_evidence(db: AsyncSession, inc: BdIncident, source_id: uuid.UUID,
                           actor_user_id: uuid.UUID, *, window_start: datetime | None = None,
                           window_end: datetime | None = None) -> BdEvidenceRequest:
    await service.get_source(db, inc.org_id, source_id)
    start = window_start or (inc.first_event_at - timedelta(minutes=15))
    end = window_end or (inc.last_event_at + timedelta(minutes=15))
    if end <= start or end - start > timedelta(hours=24):
        raise service.DetectionError("the evidence window must be positive and at most 24 hours")
    actor = inc.actor_id if inc.actor_id and ":" not in inc.actor_id else None
    req = BdEvidenceRequest(org_id=inc.org_id, incident_id=inc.id, source_id=source_id, actor_id=actor,
                            object_ref=(inc.objects or [None])[0] if len(inc.objects or []) == 1 else None,
                            window_start=start, window_end=end, status="pending", lines=[],
                            requested_by_user_id=actor_user_id)
    db.add(req)
    await db.flush()
    await audit_service.record(db, org_id=inc.org_id, actor_user_id=actor_user_id,
                               action="bd_evidence.requested", entity_type=vocab.AUDIT_ENTITY,
                               entity_id=inc.id, after={"request_id": str(req.id), "source_id": str(source_id),
                                                        "window": [start.isoformat(), end.isoformat()]})
    return req


async def pending_evidence(db: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID) -> list[dict]:
    rows = (await db.execute(select(BdEvidenceRequest).where(
        BdEvidenceRequest.org_id == org_id, BdEvidenceRequest.source_id == source_id,
        BdEvidenceRequest.status == "pending").order_by(BdEvidenceRequest.requested_at))).scalars().all()
    return [{"id": str(r.id), "actor_id": r.actor_id, "object_ref": r.object_ref,
             "window_start": r.window_start.isoformat(), "window_end": r.window_end.isoformat()} for r in rows]


MAX_EVIDENCE_LINES = 5_000


async def fulfil_evidence(db: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID,
                          request_id: uuid.UUID, lines: list[str], error: str | None) -> BdEvidenceRequest:
    req = (await db.execute(select(BdEvidenceRequest).where(
        BdEvidenceRequest.org_id == org_id, BdEvidenceRequest.id == request_id,
        BdEvidenceRequest.source_id == source_id))).scalar_one_or_none()
    if req is None:
        raise LookupError("evidence request not found")
    if req.status != "pending":
        raise service.DetectionError(f"this request is already {req.status}")
    if error:
        req.status, req.error = "failed", error[:2000]
    else:
        cleaned, any_secret = [], False
        for line in lines[:MAX_EVIDENCE_LINES]:
            text, had = redact_text(str(line)[:4000])
            cleaned.append(text)
            any_secret = any_secret or had
        req.lines, req.line_count, req.secrets_redacted = cleaned, len(cleaned), any_secret
        req.status = "fulfilled"
    req.fulfilled_at = datetime.now(UTC)
    return req


def evidence_out(r: BdEvidenceRequest, with_lines: bool = False) -> dict:
    out = {"id": str(r.id), "incident_id": str(r.incident_id), "source_id": str(r.source_id),
           "actor_id": r.actor_id, "object_ref": r.object_ref, "status": r.status,
           "window_start": r.window_start.isoformat(), "window_end": r.window_end.isoformat(),
           "line_count": r.line_count, "secrets_redacted": r.secrets_redacted, "error": r.error,
           "requested_at": r.requested_at.isoformat() if r.requested_at else None,
           "fulfilled_at": r.fulfilled_at.isoformat() if r.fulfilled_at else None}
    if with_lines:
        out["lines"] = r.lines
    return out


def lines_digest(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# ── Optional LLM summary ─────────────────────────────────────────────────────────

class _Summary(BaseModel):
    summary: str = Field(max_length=3000)


def llm_summary_enabled() -> bool:
    return os.getenv("BREACH_DETECTION_LLM_SUMMARY", "").strip().lower() in ("1", "true", "yes")


async def llm_summarise(db: AsyncSession, inc: BdIncident) -> BdIncident:
    """Rewrite the template summary in plain language. Identities are replaced by
    placeholders before anything is sent, and any failure keeps the template text."""
    if not llm_summary_enabled():
        raise service.DetectionError("LLM summaries are off (set BREACH_DETECTION_LLM_SUMMARY=1 to enable)")
    from app.llm.client import generate_structured_with_fallback

    template = inc.summary
    masked = template.replace(inc.actor_id or "\0", "USER_A") if inc.actor_id else template
    system = ("You write short incident summaries for a privacy team. Rewrite the facts given in "
              "plain English in under 150 words. Say SUSPECTED, never confirmed. Do not add facts, "
              "numbers, causes or advice that are not in the input.")
    try:
        result, _meta = await generate_structured_with_fallback(
            system=system, user=masked, schema=_Summary, agent="breach_detection", max_attempts=2)
        text = result.summary.strip()
        if not text or "SUSPECTED" not in text.upper():
            raise ValueError("summary did not keep the SUSPECTED wording")
        inc.summary = text.replace("USER_A", inc.actor_id or "USER_A") + \
            "\n\n(Written by an AI model from the signals below; the signals are the record.)"
        inc.summary_method = "llm"
    except Exception:  # noqa: BLE001 -- a summary must never break an alert
        logger.warning("breach detection LLM summary failed; keeping the template", exc_info=True)
        inc.summary = template
        inc.summary_method = "template"
    return inc

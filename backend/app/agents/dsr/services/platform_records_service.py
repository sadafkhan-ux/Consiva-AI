"""Processing records from the Consiva platform (2026-11-30).

Inside the Consiva platform the record of processing comes from the Purpose Classifier: for
each data source, the purposes a reviewer CONFIRMED for its tables, with the data held and the
client's own retention rule. The platform sends them here (PUT /api/v1/dsr/processing-records)
before it pushes a case's evidence, and they are stored as APPROVED ROPA records, so the
existing processing context (DPDP s.11(1) letters) and processor tasks read them unchanged.

Only what the platform sends is stored. Each record says whether its purpose was confirmed by a
reviewer or only proposed by the classifier; the letter says which. A table with no purpose at
all is absent, and the letter calls it undocumented rather than guessing. One record per (source, activity); a
changed record becomes a new version that supersedes the old one, an unchanged one is left as
it is, and one the platform no longer sends is superseded. Nothing is deleted.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import RopaDiscoveryRun, RopaRecordRow
from app.services import audit_service

ORIGIN = "Consiva Purpose Classifier (reviewer-confirmed)"


class PlatformActivity(BaseModel):
    processing_activity: str = Field(min_length=1, max_length=200)
    purpose: str | None = Field(default=None, max_length=1000)
    # "confirmed" by a reviewer in the Purpose Classifier, or only "proposed" by it: the letter
    # and the screens say which, so a proposal is never stated as a fact.
    purpose_status: Literal["confirmed", "proposed"] = "confirmed"
    data_elements: list[str] = Field(min_length=1, max_length=2000)  # "table.column"
    personal_data_categories: list[str] = Field(default_factory=list, max_length=100)
    retention: str | None = Field(default=None, max_length=500)
    recipients: list[str] = Field(default_factory=list, max_length=100)


class PlatformRecords(BaseModel):
    source_name: str = Field(min_length=1, max_length=200)
    activities: list[PlatformActivity] = Field(default_factory=list, max_length=500)


def _payload(a: PlatformActivity) -> dict[str, Any]:
    return {
        "processing_activity": a.processing_activity,
        "purpose": a.purpose,
        "purpose_status": a.purpose_status,
        "data_elements": sorted(set(a.data_elements)),
        "personal_data_categories": sorted(set(a.personal_data_categories)),
        "retention": a.retention,
        "recipients": sorted(set(a.recipients)),
        "processors": [],
        "origin": ORIGIN,
    }


def _hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


async def sync(
    db: AsyncSession, org_id: uuid.UUID, body: PlatformRecords, *, actor_user_id: uuid.UUID | None
) -> dict[str, int]:
    """Store the platform's records for one source as approved ROPA records."""
    now = datetime.now(UTC)
    current = {
        r.processing_activity: r
        for r in (
            await db.execute(
                select(RopaRecordRow).where(
                    RopaRecordRow.org_id == org_id,
                    RopaRecordRow.source_name == body.source_name,
                    RopaRecordRow.status == "approved",
                )
            )
        ).scalars()
    }
    run: RopaDiscoveryRun | None = None
    added = unchanged = 0
    for a in body.activities:
        payload = _payload(a)
        digest = _hash(payload)
        prev = current.get(a.processing_activity)
        if prev is not None and prev.content_hash == digest:
            unchanged += 1
            continue
        if run is None:  # one run per sync: what the records were produced by
            run = RopaDiscoveryRun(
                org_id=org_id, source_name=body.source_name, ingest_mode="evidence_push",
                status="completed", summary={"origin": ORIGIN}, requested_by_user_id=actor_user_id,
                started_at=now, completed_at=now,
            )  # fmt: skip
            db.add(run)
            await db.flush()
        if prev is not None:
            prev.status = "superseded"
        db.add(
            RopaRecordRow(
                org_id=org_id, discovery_run_id=run.id, source_name=body.source_name,
                processing_activity=a.processing_activity,
                version=(prev.version + 1) if prev is not None else 1, status="approved",
                payload=payload, content_hash=digest, review_required=False,
                supersedes_id=prev.id if prev is not None else None,
                decided_by_user_id=actor_user_id, decided_at=now,
                decision_reason="confirmed in the Consiva Purpose Classifier",
            )  # fmt: skip
        )
        added += 1
    # What the platform no longer sends (a proposed purpose since confirmed, a purpose removed)
    # is retired; records from any other origin are never touched.
    sent = {a.processing_activity for a in body.activities}
    retired = 0
    for name, row in current.items():
        if name not in sent and (row.payload or {}).get("origin") == ORIGIN:
            row.status = "superseded"
            retired += 1
    await db.flush()
    if added and run is not None:
        await audit_service.record(
            db, org_id=org_id, actor_user_id=actor_user_id, action="dsr.processing_records_synced",
            entity_type="ropa_discovery_run", entity_id=run.id,
            after={"source_name": body.source_name, "added": added, "unchanged": unchanged,
                   "retired": retired},
        )  # fmt: skip
    return {"added": added, "unchanged": unchanged, "retired": retired}

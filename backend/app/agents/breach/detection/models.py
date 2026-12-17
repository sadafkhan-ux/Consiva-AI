"""ORM models for the bd_ tables (migration 0070).

Kept in this package rather than app/db/models.py so the Breach Detection agent adds
files only and changes no existing module.
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())


def _org() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), nullable=False, index=True)


def _ts(nullable: bool = True, default: bool = False) -> Mapped[datetime | None]:
    if default:
        return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    return mapped_column(DateTime(timezone=True), nullable=nullable)


class BdSource(Base):
    __tablename__ = "bd_sources"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    name: Mapped[str] = mapped_column(String, nullable=False)
    source_kind: Mapped[str] = mapped_column(String, nullable=False)
    delivery: Mapped[str] = mapped_column(String, nullable=False, default="collector")
    token_hash: Mapped[str | None] = mapped_column(String)
    audit_status: Mapped[str] = mapped_column(String, nullable=False, default="unknown")
    audit_note: Mapped[str | None] = mapped_column(String)
    watched_objects: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_heartbeat_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(default=True)


class BdSourceHealth(Base):
    __tablename__ = "bd_source_health"
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bd_sources.id", ondelete="CASCADE"), primary_key=True
    )
    org_id: Mapped[uuid.UUID] = _org()
    last_event_at: Mapped[datetime | None] = _ts()
    last_batch_at: Mapped[datetime | None] = _ts()
    events_last_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lag_seconds: Mapped[int | None] = mapped_column(Integer)
    gap_alerted_at: Mapped[datetime | None] = _ts()
    updated_at: Mapped[datetime] = _ts(default=True)


class BdIngestBatch(Base):
    __tablename__ = "bd_ingest_batches"
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String, primary_key=True)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    received_at: Mapped[datetime] = _ts(default=True)


class BdContext(Base):
    __tablename__ = "bd_context"
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    service_accounts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    admin_users: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    scheduled_jobs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    maintenance_windows: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    trusted_ip_prefixes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    business_hours: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    escalation_chain: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    ack_minutes: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    bulk_row_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=10000)
    bulk_file_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _ts(default=True)


class BdEvent(Base):
    __tablename__ = "bd_events"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    event_id: Mapped[str] = mapped_column(String, nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    source_kind: Mapped[str] = mapped_column(String, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String)
    actor_type: Mapped[str | None] = mapped_column(String)
    actor_ip: Mapped[str | None] = mapped_column(String)
    actor_geo: Mapped[str | None] = mapped_column(String)
    action: Mapped[str] = mapped_column(String, nullable=False)
    object_kind: Mapped[str | None] = mapped_column(String)
    object_ref: Mapped[str | None] = mapped_column(String)
    pii_categories: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    rows_count: Mapped[int | None] = mapped_column(BigInteger)
    files_count: Mapped[int | None] = mapped_column(Integer)
    bytes_count: Mapped[int | None] = mapped_column(BigInteger)
    query_shape: Mapped[str | None] = mapped_column(String)
    raw_ref: Mapped[str | None] = mapped_column(String)
    received_at: Mapped[datetime] = _ts(default=True)


class BdAggregate(Base):
    __tablename__ = "bd_aggregates"
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String, primary_key=True)
    object_ref: Mapped[str] = mapped_column(String, primary_key=True)
    hour_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_read: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    files_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    query_shapes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)


class BdBaseline(Base):
    __tablename__ = "bd_baselines"
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String, primary_key=True)
    object_ref: Mapped[str] = mapped_column(String, primary_key=True)
    features: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    first_seen_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)


class BdRuleSetting(Base):
    __tablename__ = "bd_rules"
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    severity_override: Mapped[str | None] = mapped_column(String)
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _ts(default=True)


class BdIncident(Base):
    __tablename__ = "bd_incidents"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    reference: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default="open")
    severity: Mapped[str] = mapped_column(String, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    title: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(String, nullable=False)
    summary_method: Mapped[str] = mapped_column(String, nullable=False, default="template")
    objects: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    stages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    pii_categories: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    estimated_people: Mapped[int | None] = mapped_column(BigInteger)
    first_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    acknowledged_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    acknowledged_at: Mapped[datetime | None] = _ts()
    agent4_incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    opened_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    opened_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)


class BdSignal(Base):
    __tablename__ = "bd_signals"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    detector: Mapped[str] = mapped_column(String, nullable=False)
    rule_id: Mapped[str | None] = mapped_column(String)
    attack_technique: Mapped[str | None] = mapped_column(String)
    severity: Mapped[str] = mapped_column(String, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    stage: Mapped[str | None] = mapped_column(String)
    title: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String)
    object_ref: Mapped[str | None] = mapped_column(String)
    event_ref: Mapped[str | None] = mapped_column(String)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    suppressed_reason: Mapped[str | None] = mapped_column(String)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = _ts(default=True)


class BdCanary(Base):
    __tablename__ = "bd_canaries"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    kind: Mapped[str] = mapped_column(String, nullable=False)
    identifier: Mapped[str] = mapped_column(String, nullable=False)
    placed_in: Mapped[str | None] = mapped_column(String)
    last_verified_at: Mapped[datetime | None] = _ts()
    last_hit_at: Mapped[datetime | None] = _ts()
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = _ts(default=True)


class BdNotification(Base):
    __tablename__ = "bd_notifications"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    recipient: Mapped[str | None] = mapped_column(String)
    channel: Mapped[str] = mapped_column(String, nullable=False, default="in_app")
    delivery_status: Mapped[str] = mapped_column(String, nullable=False, default="queued")
    ack_due_at: Mapped[datetime | None] = _ts()
    acknowledged_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    acknowledged_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(default=True)


class BdFeedback(Base):
    __tablename__ = "bd_feedback"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _ts(default=True)


class BdEvidenceRequest(Base):
    __tablename__ = "bd_evidence_requests"
    id: Mapped[uuid.UUID] = _pk()
    org_id: Mapped[uuid.UUID] = _org()
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_id: Mapped[str | None] = mapped_column(String)
    object_ref: Mapped[str | None] = mapped_column(String)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending")
    lines: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    line_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    secrets_redacted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(String)
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    requested_at: Mapped[datetime] = _ts(default=True)
    fulfilled_at: Mapped[datetime | None] = _ts()

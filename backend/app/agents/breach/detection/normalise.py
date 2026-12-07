"""One event shape for every source (build plan, "Data model").

Collectors send events already in this shape. SaaS audit records (Google Workspace,
Microsoft 365) are converted here, so rules and baselines are written once for all
sources. Raw query text is never accepted: a collector sends `query_shape` (a
fingerprint without literals) and `flags` it worked out next to the database.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, Field, field_validator

from app.agents.breach.detection import vocab


class Actor(BaseModel):
    id: str | None = Field(default=None, max_length=320)
    type: str = "unknown"
    ip: str | None = Field(default=None, max_length=64)
    geo: str | None = Field(default=None, max_length=8)
    device: str | None = Field(default=None, max_length=200)

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        return v if v in vocab.ACTOR_TYPES else "unknown"


class ObjectRef(BaseModel):
    kind: str | None = None
    ref: str | None = Field(default=None, max_length=500)
    pii_tag_id: str | None = Field(default=None, max_length=200)

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str | None) -> str | None:
        if v is not None and v not in vocab.OBJECT_KINDS:
            raise ValueError(f"object.kind must be one of {sorted(vocab.OBJECT_KINDS)}")
        return v


class Volume(BaseModel):
    rows: int | None = Field(default=None, ge=0)
    files: int | None = Field(default=None, ge=0)
    bytes: int | None = Field(default=None, ge=0)


class NormalisedEvent(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    source_kind: str
    occurred_at: datetime
    actor: Actor = Field(default_factory=Actor)
    action: str
    object: ObjectRef = Field(default_factory=ObjectRef)
    volume: Volume = Field(default_factory=Volume)
    query_shape: str | None = Field(default=None, max_length=200)
    raw_ref: str | None = Field(default=None, max_length=500)
    # Facts the collector established next to the database, so raw SQL never has to
    # leave the client: export_command, no_where, paginated_full_read, schema_enum,
    # grant_or_role, mass_write, share_scope ('anyone'|'external_domain'), target_domain.
    flags: dict = Field(default_factory=dict)
    # PII categories for a FILE, from a file PII scan. Tables are looked up in the
    # inventory instead and this field is ignored for them.
    pii_categories: list[str] = Field(default_factory=list)

    @field_validator("source_kind")
    @classmethod
    def _source(cls, v: str) -> str:
        if v not in vocab.SOURCE_KINDS:
            raise ValueError(f"source_kind must be one of {sorted(vocab.SOURCE_KINDS)}")
        return v

    @field_validator("action")
    @classmethod
    def _action(cls, v: str) -> str:
        if v not in vocab.ACTIONS:
            raise ValueError(f"action must be one of {sorted(vocab.ACTIONS)}")
        return v

    @field_validator("occurred_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return v if v.tzinfo else v.replace(tzinfo=UTC)

    @field_validator("flags")
    @classmethod
    def _no_raw_sql(cls, v: dict) -> dict:
        for banned in ("query", "sql", "statement", "raw", "query_text"):
            if banned in v:
                raise ValueError("raw query text must stay at the client; send query_shape and flags")
        return v


# ── SaaS adapters ────────────────────────────────────────────────────────────────

_GWS_ACTIONS = {
    "download": "download", "view": "read", "edit": "write", "delete": "delete",
    "trash": "delete", "change_acl_editors": "permission_change",
    "change_document_visibility": "share_external", "change_user_access": "share_external",
    "login_success": "login", "login_failure": "login_failed",
}


def from_google_workspace(item: dict) -> list[NormalisedEvent]:
    """Admin Reports API activity item (drive or login application) -> events."""
    out: list[NormalisedEvent] = []
    actor = item.get("actor") or {}
    when = (item.get("id") or {}).get("time")
    base_id = (item.get("id") or {}).get("uniqueQualifier") or ""
    for i, ev in enumerate(item.get("events") or []):
        name = ev.get("name") or ""
        action = _GWS_ACTIONS.get(name)
        if not action or not when:
            continue
        params = {p.get("name"): p.get("value") or p.get("boolValue") or p.get("multiValue")
                  for p in ev.get("parameters") or []}
        flags: dict = {}
        visibility = str(params.get("visibility") or "")
        if visibility in ("people_with_link", "public_on_the_web"):
            flags["share_scope"] = "anyone"
            action = "share_external"
        elif visibility == "shared_externally":
            flags["share_scope"] = "external_domain"
            action = "share_external"
        out.append(NormalisedEvent(
            event_id=f"gws:{base_id}:{i}", source_kind="gdrive",
            occurred_at=datetime.fromisoformat(str(when).replace("Z", "+00:00")),
            actor=Actor(id=actor.get("email"), type="human" if actor.get("email") else "unknown",
                        ip=item.get("ipAddress")),
            action=action,
            object=ObjectRef(kind="file" if params.get("doc_id") else "account",
                             ref=params.get("doc_id") or actor.get("email")),
            volume=Volume(files=1 if params.get("doc_id") else None),
            flags=flags,
        ))
    return out


_M365_ACTIONS = {
    "FileDownloaded": "download", "FileAccessed": "read", "FileModified": "write",
    "FileDeleted": "delete", "AnonymousLinkCreated": "share_external",
    "SharingInvitationCreated": "share_external", "SharingSet": "share_external",
    "UserLoggedIn": "login", "UserLoginFailed": "login_failed",
}


def from_m365(record: dict) -> NormalisedEvent | None:
    """Office 365 Management Activity API record -> event, or None if not relevant."""
    action = _M365_ACTIONS.get(record.get("Operation") or "")
    if not action or not record.get("CreationTime") or not record.get("Id"):
        return None
    flags: dict = {}
    if record.get("Operation") == "AnonymousLinkCreated":
        flags["share_scope"] = "anyone"
    elif action == "share_external" and record.get("TargetUserOrGroupType") == "Guest":
        flags["share_scope"] = "external_domain"
    is_file = bool(record.get("ObjectId")) and action != "login" and action != "login_failed"
    return NormalisedEvent(
        event_id=f"m365:{record['Id']}", source_kind="m365",
        occurred_at=datetime.fromisoformat(str(record["CreationTime"]).replace("Z", "") + "+00:00"),
        actor=Actor(id=record.get("UserId"), type="human" if record.get("UserType") in (0, "0", None) else "service",
                    ip=record.get("ClientIP")),
        action=action,
        object=ObjectRef(kind="file" if is_file else "account",
                         ref=record.get("ObjectId") if is_file else record.get("UserId")),
        volume=Volume(files=1 if is_file else None),
        flags=flags,
    )

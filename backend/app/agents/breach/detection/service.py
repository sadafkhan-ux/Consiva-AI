"""Breach Detection: ingest -> detect -> score -> correlate -> alert.

Runs inline on each ingested batch, so an alert exists within seconds of the batch
arriving and no worker change is needed. Everything is tenant-scoped by org_id and
row-level security.

What this does NOT do: block, contain, or tell a regulator anything. It never opens an
Agent 4 incident on its own -- see handoff.py, which runs only when a person clicks.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.breach.detection import inventory as inv_mod
from app.agents.breach.detection import rules as rules_mod
from app.agents.breach.detection import scoring, vocab
from app.agents.breach.detection.models import (
    BdAggregate,
    BdBaseline,
    BdCanary,
    BdContext,
    BdEvent,
    BdFeedback,
    BdIncident,
    BdIngestBatch,
    BdNotification,
    BdRuleSetting,
    BdSignal,
    BdSource,
    BdSourceHealth,
)
from app.agents.breach.detection.normalise import NormalisedEvent
from app.services import audit_service

MAX_BATCH = 5_000


class DetectionError(ValueError):
    """A request the detection agent refuses, with a reason a person can act on."""


# ── Sources and collector tokens ─────────────────────────────────────────────────

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def register_source(db: AsyncSession, org_id: uuid.UUID, *, name: str, source_kind: str,
                          delivery: str, actor_user_id: uuid.UUID | None) -> tuple[BdSource, str | None]:
    """Register an activity source. A collector source gets a token, returned ONCE."""
    if source_kind not in vocab.SOURCE_KINDS:
        raise DetectionError(f"source_kind must be one of {sorted(vocab.SOURCE_KINDS)}")
    if delivery not in ("collector", "api_poll", "direct"):
        raise DetectionError("delivery must be collector, api_poll or direct")
    existing = (await db.execute(select(BdSource).where(
        BdSource.org_id == org_id, BdSource.name == name))).scalar_one_or_none()
    if existing:
        raise DetectionError(f"a source named {name!r} is already registered")
    token = secrets.token_urlsafe(32) if delivery == "collector" else None
    src = BdSource(org_id=org_id, name=name, source_kind=source_kind, delivery=delivery,
                   token_hash=hash_token(token) if token else None, watched_objects=[])
    db.add(src)
    await db.flush()
    db.add(BdSourceHealth(source_id=src.id, org_id=org_id))
    await audit_service.record(db, org_id=org_id, actor_user_id=actor_user_id,
                               action="bd_source.registered", entity_type="bd_source",
                               entity_id=src.id, after={"name": name, "kind": source_kind,
                                                        "delivery": delivery})
    return src, token


async def rotate_token(db: AsyncSession, src: BdSource, actor_user_id: uuid.UUID | None) -> str:
    token = secrets.token_urlsafe(32)
    src.token_hash = hash_token(token)
    src.delivery = "collector"
    await audit_service.record(db, org_id=src.org_id, actor_user_id=actor_user_id,
                               action="bd_source.token_rotated", entity_type="bd_source",
                               entity_id=src.id)
    return token


async def authenticate_collector(db: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID,
                                 token: str) -> BdSource | None:
    src = (await db.execute(select(BdSource).where(
        BdSource.org_id == org_id, BdSource.id == source_id))).scalar_one_or_none()
    if not src or not src.enabled or not src.token_hash:
        return None
    if not hmac.compare_digest(src.token_hash, hash_token(token)):
        return None
    return src


async def get_source(db: AsyncSession, org_id: uuid.UUID, source_id: uuid.UUID) -> BdSource:
    src = (await db.execute(select(BdSource).where(
        BdSource.org_id == org_id, BdSource.id == source_id))).scalar_one_or_none()
    if not src:
        raise LookupError("source not found")
    return src


# ── Context form ─────────────────────────────────────────────────────────────────

async def get_context(db: AsyncSession, org_id: uuid.UUID) -> BdContext:
    ctx = await db.get(BdContext, org_id)
    if ctx is None:
        ctx = BdContext(org_id=org_id, service_accounts=[], admin_users=[], scheduled_jobs=[],
                        maintenance_windows=[], trusted_ip_prefixes=[],
                        business_hours={"from_hour": 9, "to_hour": 19}, escalation_chain=[],
                        ack_minutes=dict(vocab.DEFAULT_ACK_MINUTES),
                        bulk_row_threshold=10_000, bulk_file_threshold=50)
    return ctx


async def save_context(db: AsyncSession, org_id: uuid.UUID, values: dict,
                       actor_user_id: uuid.UUID | None) -> BdContext:
    ctx = await get_context(db, org_id)
    for key, value in values.items():
        if value is not None and hasattr(ctx, key):
            setattr(ctx, key, value)
    ctx.updated_by_user_id = actor_user_id
    ctx.updated_at = datetime.now(UTC)
    await db.merge(ctx)
    await audit_service.record(db, org_id=org_id, actor_user_id=actor_user_id,
                               action="bd_context.updated", entity_type="bd_context",
                               entity_id=org_id, after={"fields": sorted(values)})
    return ctx


def outside_hours(moment: datetime, hours: dict | None) -> bool:
    """Business hours are in the client's local time; `utc_offset_minutes` defaults to
    India (330). Weekends (Sat, Sun) count as outside hours unless `weekend_working`."""
    hours = hours or {}
    local = moment + timedelta(minutes=int(hours.get("utc_offset_minutes", 330)))
    if local.weekday() >= 5 and not hours.get("weekend_working"):
        return True
    return not (int(hours.get("from_hour", 9)) <= local.hour < int(hours.get("to_hour", 19)))


def _service_map(ctx: BdContext) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for sa in ctx.service_accounts or []:
        if isinstance(sa, dict) and sa.get("id"):
            out[str(sa["id"]).lower()] = set(sa.get("allowed_actions") or [])
        elif isinstance(sa, str):
            out[sa.lower()] = set()
    return out


# ── Ingest ───────────────────────────────────────────────────────────────────────

async def ingest(db: AsyncSession, org_id: uuid.UUID, src: BdSource, batch_id: str,
                 events: list[NormalisedEvent], *, now: datetime | None = None) -> dict:
    """Detect on one batch. Idempotent by batch_id: a retried batch is acknowledged and
    not processed twice."""
    moment = now or datetime.now(UTC)
    if len(events) > MAX_BATCH:
        raise DetectionError(f"a batch holds at most {MAX_BATCH} events")
    seen = await db.get(BdIngestBatch, (org_id, src.id, batch_id))
    if seen is not None:
        return {"batch_id": batch_id, "duplicate": True, "accepted": seen.event_count,
                "signals": 0, "alerts": []}
    db.add(BdIngestBatch(org_id=org_id, source_id=src.id, batch_id=batch_id,
                         event_count=len(events)))

    inventory = await inv_mod.load(db, org_id)
    ctx_row = await get_context(db, org_id)
    services = _service_map(ctx_row)
    admins = frozenset(str(a).lower() for a in ctx_row.admin_users or [])
    settings = (await db.execute(select(BdRuleSetting).where(BdRuleSetting.org_id == org_id))).scalars().all()
    disabled = frozenset(s.rule_id for s in settings if not s.enabled)
    overrides = {s.rule_id: s.severity_override for s in settings if s.severity_override}
    canaries = (await db.execute(select(BdCanary).where(
        BdCanary.org_id == org_id, BdCanary.active.is_(True)))).scalars().all()
    canary_ids = frozenset(c.identifier.lower() for c in canaries)
    table_rows = await _snapshot_row_counts(db, org_id, src)
    repeats: dict[tuple, BdSignal] = {}
    reopened: list[BdSignal] = []

    stored = 0
    signals: list[BdSignal] = []
    for ev in sorted(events, key=lambda e: e.occurred_at):
        cats = inventory.categories_for(ev.object.kind, ev.object.ref, ev.pii_categories)
        if ev.object.kind in (None, "table", "report") and ev.object.ref and not cats and ev.object.pii_tag_id:
            cats = ["Potential Personal Data (free text)"]   # tagged by the source, not in ROPA yet
        actor = (ev.actor.id or "unknown").lower()
        known_ips, known_geos = None, None
        if ev.action == "login" and actor != "unknown":
            known_ips, known_geos = await _login_profile(db, org_id, actor)
        failed = 0
        if ev.action == "login_failed":
            failed = 1 + (await db.execute(select(func.count()).select_from(BdEvent).where(
                BdEvent.org_id == org_id, func.lower(BdEvent.actor_id) == actor,
                BdEvent.action == "login_failed",
                BdEvent.occurred_at >= ev.occurred_at - timedelta(minutes=10),
                BdEvent.occurred_at <= ev.occurred_at,
                BdEvent.event_id != ev.event_id))).scalar_one()
        first_touch = bool(cats and ev.object.ref and actor != "unknown"
                           and await db.get(BdBaseline, (org_id, actor, ev.object.ref)) is None)
        ctx = rules_mod.RuleContext(
            failed_logins_10min=failed, first_touch=first_touch,
            outside_business_hours=outside_hours(ev.occurred_at, ctx_row.business_hours),
            pii_categories=cats, admin_users=admins, service_accounts=services,
            bulk_row_threshold=ctx_row.bulk_row_threshold, bulk_file_threshold=ctx_row.bulk_file_threshold,
            in_maintenance=rules_mod.in_window(ev.occurred_at, ctx_row.maintenance_windows),
            known_ips=known_ips, known_geos=known_geos,
            trusted_ip_prefixes=tuple(str(p) for p in ctx_row.trusted_ip_prefixes or []),
            canary_identifiers=canary_ids,
        )

        # Store only events on personal-data objects, logins and canary touches.
        if cats or ev.action in ("login", "login_failed") or "R10" not in disabled and rules_mod._r10_canary(ev, ctx):
            stored += await _store_event(db, org_id, src, ev, cats)

        hits = rules_mod.evaluate(ev, ctx, disabled=disabled, overrides=overrides)
        suppressed = rules_mod.suppression_reason(ev, ctx, ctx_row.scheduled_jobs)
        people = scoring.estimate_people(ev.volume.rows, ev.volume.files)
        whole_table = scoring.is_whole_table(ev.action, ev.flags, on_pii=bool(cats))
        volume_basis = "rows" if people else "unknown"
        if not people and whole_table:
            people = table_rows.get((ev.object.ref or "").lower())
            volume_basis = "snapshot_row_count" if people else "unknown_whole_table"
        sens = inv_mod.sensitivity(cats)
        for hit in hits:
            is_canary = hit.rule.rule_id == "R10"
            score = 100.0 if is_canary else scoring.signal_score(
                scoring.STRENGTH[hit.severity], sens if cats else max(sens, 0.4), people,
                whole_table=whole_table)
            is_suppressed = bool(suppressed) and not is_canary
            if not is_canary:
                key = (hit.rule.rule_id, actor, ev.object.ref, is_suppressed)
                prior = repeats.get(key) or await _recent_same_signal(db, org_id, key, ev.occurred_at)
                if prior is not None:
                    _merge_repeat(prior, score, people, ev.occurred_at)
                    repeats[key] = prior
                    if prior not in signals and prior not in reopened:
                        reopened.append(prior)
                    continue
            sig = BdSignal(
                org_id=org_id, detector="canary" if is_canary else "rule", rule_id=hit.rule.rule_id,
                attack_technique=hit.rule.attack, severity=hit.severity, score=score,
                stage=hit.rule.stage, title=hit.rule.title, reason=hit.reason, actor_id=actor,
                object_ref=ev.object.ref, event_ref=ev.event_id,
                inputs={"pii_categories": cats, "sensitivity": sens, "people_estimate": people,
                        "volume_basis": volume_basis,
                        "source": src.name, "source_kind": ev.source_kind, "ip": ev.actor.ip,
                        "geo": ev.actor.geo},
                suppressed=is_suppressed,
                suppressed_reason=None if is_canary else suppressed,
                occurred_at=ev.occurred_at,
            )
            signals.append(sig)
            if not is_canary:
                repeats[(hit.rule.rule_id, actor, ev.object.ref, is_suppressed)] = sig
            if is_canary:
                for c in canaries:
                    if c.identifier.lower() in (actor, (ev.object.ref or "").lower()):
                        c.last_hit_at = ev.occurred_at

        if cats and ev.object.ref and actor != "unknown":
            sig = await _update_aggregate_and_baseline(db, org_id, actor, ev, cats, sens, people)
            if sig is not None:
                sig.suppressed = bool(suppressed)
                sig.suppressed_reason = suppressed
                signals.append(sig)
        if ev.action == "login" and actor != "unknown":
            await _remember_login(db, org_id, actor, ev)

    for s in signals:
        db.add(s)
    await db.flush()
    touched = await correlate(db, org_id, [s for s in signals if not s.suppressed], now=moment)
    # A repeat folded into a signal from an earlier batch can raise its score: refresh
    # that signal's alert too.
    for prior in reopened:
        if prior.incident_id is None or any(i.id == prior.incident_id for i in touched):
            continue
        inc = await db.get(BdIncident, prior.incident_id)
        if inc is not None:
            await _recompute(db, inc)
            inc.updated_at = moment
            touched.append(inc)
    await _touch_health(db, org_id, src, events, moment)
    return {
        "batch_id": batch_id, "duplicate": False, "accepted": len(events), "stored": stored,
        "signals": len(signals), "suppressed": sum(1 for s in signals if s.suppressed),
        "alerts": [{"id": str(i.id), "reference": i.reference, "severity": i.severity} for i in touched],
    }


REPEAT_WINDOW = timedelta(minutes=vocab.CORRELATION_WINDOW_MINUTES)
_ACTIVE = ("open", "acknowledged", "escalated")


async def _snapshot_row_counts(db, org_id, src) -> dict[str, int]:
    """Latest snapshot row count per table for this source: the upper bound used when a
    whole-table action arrives without its own row count."""
    key = f"*snapshot*:{src.id}"
    row = await db.get(BdBaseline, (org_id, key, key))
    tables = ((row.features or {}).get("tables") or {}) if row else {}
    return {t.lower(): int(v["row_count"]) for t, v in tables.items()
            if isinstance(v, dict) and v.get("row_count")}


async def _recent_same_signal(db, org_id, key, at: datetime) -> BdSignal | None:
    """The same rule, user and object within the last 60 minutes, still on an alert
    nobody has decided on yet. A repeat after a decision starts a fresh signal."""
    rule_id, actor, obj, is_suppressed = key
    return (await db.execute(
        select(BdSignal).outerjoin(BdIncident, BdIncident.id == BdSignal.incident_id).where(
            BdSignal.org_id == org_id, BdSignal.rule_id == rule_id, BdSignal.actor_id == actor,
            BdSignal.object_ref.is_(None) if obj is None else BdSignal.object_ref == obj,
            BdSignal.suppressed.is_(is_suppressed), BdSignal.detector == "rule",
            BdSignal.occurred_at >= at - REPEAT_WINDOW, BdSignal.occurred_at <= at,
            or_(BdSignal.incident_id.is_(None), BdIncident.status.in_(_ACTIVE)),
        ).order_by(BdSignal.occurred_at.desc()).limit(1))).scalar_one_or_none()


def _merge_repeat(sig: BdSignal, score: float, people: int | None, at: datetime) -> None:
    """Fold a repeat of the same finding into one signal: count it, keep the highest
    score and people estimate, and remember when it was last seen."""
    inp = dict(sig.inputs or {})
    count = int(inp.get("repeat_count") or 1) + 1
    base = inp.get("base_reason") or sig.reason
    inp.update(repeat_count=count, base_reason=base)
    last = inp.get("last_seen_at")
    if not last or datetime.fromisoformat(last) < at:
        inp["last_seen_at"] = at.isoformat()
    if people and people > int(inp.get("people_estimate") or 0):
        inp["people_estimate"] = people
    sig.inputs = inp
    sig.reason = f"{base} (seen {count} times)"
    if score > (sig.score or 0):
        sig.score = score


async def _store_event(db, org_id, src, ev: NormalisedEvent, cats) -> int:
    exists = (await db.execute(select(BdEvent.id).where(
        BdEvent.org_id == org_id, BdEvent.event_id == ev.event_id))).first()
    if exists:
        return 0
    db.add(BdEvent(
        org_id=org_id, event_id=ev.event_id, source_id=src.id, source_kind=ev.source_kind,
        occurred_at=ev.occurred_at, actor_id=ev.actor.id, actor_type=ev.actor.type,
        actor_ip=ev.actor.ip, actor_geo=ev.actor.geo, action=ev.action,
        object_kind=ev.object.kind, object_ref=ev.object.ref, pii_categories=cats,
        rows_count=ev.volume.rows, files_count=ev.volume.files, bytes_count=ev.volume.bytes,
        query_shape=ev.query_shape, raw_ref=ev.raw_ref,
    ))
    return 1


async def _login_profile(db, org_id, actor) -> tuple[set[str] | None, set[str] | None]:
    row = await db.get(BdBaseline, (org_id, actor, "*login*"))
    if row is None:
        return None, None      # first time we see this user: learn, do not alert
    f = row.features or {}
    return set(f.get("ips") or []), set(f.get("geos") or [])


async def _remember_login(db, org_id, actor, ev: NormalisedEvent) -> None:
    row = await db.get(BdBaseline, (org_id, actor, "*login*"))
    if row is None:
        row = BdBaseline(org_id=org_id, actor_id=actor, object_ref="*login*", features={})
        db.add(row)
    f = dict(row.features or {})
    ips = list(dict.fromkeys((f.get("ips") or []) + ([ev.actor.ip] if ev.actor.ip else [])))[-200:]
    geos = list(dict.fromkeys((f.get("geos") or []) + ([ev.actor.geo] if ev.actor.geo else [])))[-50:]
    row.features = {"ips": ips, "geos": geos}
    row.updated_at = datetime.now(UTC)


async def _update_aggregate_and_baseline(db, org_id, actor, ev: NormalisedEvent, cats, sens,
                                         people) -> BdSignal | None:
    """Hourly aggregate per user x PII object, and a z-score check against the previous
    14 days once at least 14 days of history exist for that pair."""
    hour = ev.occurred_at.replace(minute=0, second=0, microsecond=0)
    obj = ev.object.ref
    agg = await db.get(BdAggregate, (org_id, actor, obj, hour))
    if agg is None:
        agg = BdAggregate(org_id=org_id, actor_id=actor, object_ref=obj, hour_start=hour,
                          events=0, rows_read=0, files_read=0, query_shapes=[])
        db.add(agg)
    agg.events = (agg.events or 0) + 1
    if ev.action in ("read", "export", "download"):
        agg.rows_read = (agg.rows_read or 0) + (ev.volume.rows or 0)
        agg.files_read = (agg.files_read or 0) + (ev.volume.files or 0)
    if ev.query_shape and ev.query_shape not in (agg.query_shapes or []):
        agg.query_shapes = (agg.query_shapes or []) + [ev.query_shape]

    base = await db.get(BdBaseline, (org_id, actor, obj))
    if base is None:
        db.add(BdBaseline(org_id=org_id, actor_id=actor, object_ref=obj, features={},
                          first_seen_at=ev.occurred_at))
        return None
    if ev.occurred_at - base.first_seen_at < timedelta(days=vocab.BASELINE_MIN_DAYS):
        return None            # still learning
    since = hour - timedelta(days=14)
    history = (await db.execute(select(BdAggregate.rows_read, BdAggregate.files_read).where(
        BdAggregate.org_id == org_id, BdAggregate.actor_id == actor, BdAggregate.object_ref == obj,
        BdAggregate.hour_start >= since, BdAggregate.hour_start < hour))).all()
    # Hours with no activity count as zero, otherwise a quiet user's baseline is inflated.
    hours = 14 * 24
    values = [float(r[0] + r[1]) for r in history] + [0.0] * max(0, hours - len(history))
    current = float((agg.rows_read or 0) + (agg.files_read or 0))
    z = scoring.zscore(values, current)
    base.features = {"mean_per_hour": sum(values) / len(values), "last_z": z}
    base.updated_at = datetime.now(UTC)
    if z is None or z < vocab.BASELINE_Z_THRESHOLD:
        return None
    strength = scoring.anomaly_strength(z)
    return BdSignal(
        org_id=org_id, detector="baseline", rule_id="B01", attack_technique="T1213",
        severity=scoring.band(scoring.signal_score(strength, sens, people)),
        score=scoring.signal_score(strength, sens, people), stage=vocab.STAGE_COLLECTION,
        title="Unusual volume for this user on a PII object",
        reason=f"{actor} read {int(current)} rows/files from {obj} this hour; z-score {z:.1f} "
               f"against their 14-day hourly average",
        actor_id=actor, object_ref=obj, event_ref=ev.event_id,
        inputs={"z": round(z, 2), "pii_categories": cats, "sensitivity": sens},
        occurred_at=ev.occurred_at,
    )


# ── Correlation into alerts ──────────────────────────────────────────────────────

def _reference() -> str:
    return "DET-" + secrets.token_hex(4).upper()


async def correlate(db: AsyncSession, org_id: uuid.UUID, signals: list[BdSignal], *,
                    now: datetime | None = None) -> list[BdIncident]:
    """Group signals by user within a 60-minute window into one alert. A chain (new-IP
    login -> schema enumeration -> bulk read -> export) scores above any single step."""
    moment = now or datetime.now(UTC)
    window = timedelta(minutes=vocab.CORRELATION_WINDOW_MINUTES)
    by_actor: dict[str, list[BdSignal]] = defaultdict(list)
    for s in signals:
        by_actor[s.actor_id or "unknown"].append(s)

    touched: list[BdIncident] = []
    for actor, group in by_actor.items():
        group.sort(key=lambda s: s.occurred_at)
        for sig in group:
            inc = (await db.execute(select(BdIncident).where(
                BdIncident.org_id == org_id, BdIncident.actor_id == actor,
                BdIncident.status.in_(("open", "acknowledged", "escalated")),
                BdIncident.last_event_at >= sig.occurred_at - window,
            ).order_by(BdIncident.last_event_at.desc()).limit(1))).scalar_one_or_none()
            if inc is None:
                inc = BdIncident(org_id=org_id, reference=_reference(), actor_id=actor, status="open",
                                 severity="low", score=0, title="", summary="", objects=[], stages=[],
                                 pii_categories=[], first_event_at=sig.occurred_at,
                                 last_event_at=sig.occurred_at)
                db.add(inc)
                await db.flush()
            sig.incident_id = inc.id
            before = inc.severity
            await _recompute(db, inc)
            inc.updated_at = moment
            if inc not in touched:
                touched.append(inc)
            if before != inc.severity or not await _has_notification(db, inc):
                await _notify(db, inc, level=1, now=moment)
    return touched


async def _recompute(db: AsyncSession, inc: BdIncident) -> None:
    await db.flush()
    sigs = (await db.execute(select(BdSignal).where(
        BdSignal.org_id == inc.org_id, BdSignal.incident_id == inc.id,
        BdSignal.suppressed.is_(False)).order_by(BdSignal.occurred_at))).scalars().all()
    if not sigs:
        return
    stages = {s.stage for s in sigs if s.stage}
    has_canary = any(s.detector == "canary" for s in sigs)
    inc.score = scoring.incident_score([s.score for s in sigs], stages)
    inc.severity = scoring.incident_severity(inc.score, has_canary)
    inc.stages = scoring.ordered_stages(stages)
    inc.objects = sorted({s.object_ref for s in sigs if s.object_ref})[:50]
    cats: set[str] = set()
    people = 0
    for s in sigs:
        cats.update((s.inputs or {}).get("pii_categories") or [])
        people = max(people, int((s.inputs or {}).get("people_estimate") or 0))
    inc.pii_categories = sorted(cats)
    inc.estimated_people = people or None
    inc.first_event_at = min(s.occurred_at for s in sigs)
    inc.last_event_at = max(_last_seen(s) for s in sigs)
    top = max(sigs, key=lambda s: s.score)
    inc.title = ("Suspected breach: canary touched" if has_canary
                 else f"Suspected: {scoring.alert_title(top.title)}")[:300]
    ctx = await get_context(db, inc.org_id)
    inc.summary = summarise(inc, sigs, utc_offset_minutes=int(
        (ctx.business_hours or {}).get("utc_offset_minutes", 330)))
    inc.summary_method = "template"     # new signals: any earlier AI wording is out of date


def _last_seen(s: BdSignal) -> datetime:
    last = (s.inputs or {}).get("last_seen_at")
    return max(s.occurred_at, datetime.fromisoformat(last)) if last else s.occurred_at


def summarise(inc: BdIncident, sigs: list[BdSignal], *, utc_offset_minutes: int = 0) -> str:
    """Deterministic summary. Always says SUSPECTED: an alert is not a confirmed breach,
    and wording it as one could start a legal clock on a false positive. Times are in
    the client's local time from the context form (default UTC), labelled."""
    shift = timedelta(minutes=utc_offset_minutes)
    tz = scoring.tz_label(utc_offset_minutes)
    lines = [
        f"SUSPECTED personal-data incident involving {inc.actor_id or 'an unknown actor'} "
        f"between {inc.first_event_at + shift:%Y-%m-%d %H:%M} and {inc.last_event_at + shift:%H:%M} {tz}.",
        f"Severity {inc.severity} (score {inc.score:.0f}/100) from {len(sigs)} signal(s)"
        + (f" across stages {', '.join(inc.stages)}." if inc.stages else "."),
    ]
    if inc.pii_categories:
        lines.append("Personal data on the objects involved: " + ", ".join(inc.pii_categories) + ".")
    if inc.estimated_people:
        lines.append(f"Up to {inc.estimated_people:,} people could be affected (upper bound from row counts).")
    lines.append("What was seen:")
    for s in sigs[:12]:
        lines.append(f"- {s.occurred_at + shift:%H:%M} [{s.rule_id or s.detector}] {s.reason}")
    if len(sigs) > 12:
        lines.append(f"- ... and {len(sigs) - 12} more")
    lines.append("Nothing has been confirmed. A person must review this before an incident is opened.")
    return "\n".join(lines)


# ── Notifications, acknowledgement, escalation ───────────────────────────────────

async def _has_notification(db, inc) -> bool:
    return (await db.execute(select(func.count()).select_from(BdNotification).where(
        BdNotification.org_id == inc.org_id, BdNotification.incident_id == inc.id))).scalar_one() > 0


async def _notify(db, inc: BdIncident, *, level: int, now: datetime) -> list[BdNotification]:
    ctx = await get_context(db, inc.org_id)
    ack = {**vocab.DEFAULT_ACK_MINUTES, **(ctx.ack_minutes or {})}
    due = now + timedelta(minutes=int(ack.get(inc.severity, 60)))
    chain = [c for c in ctx.escalation_chain or [] if int(c.get("level", 1)) == level] or (
        [{"name": "security contact (not configured)"}] if level == 1 else [])
    out = []
    for contact in chain:
        channels = [ch for ch in ("email", "phone", "chat") if contact.get(ch)] or ["in_app"]
        for ch in channels:
            n = BdNotification(org_id=inc.org_id, incident_id=inc.id, level=level,
                               recipient=contact.get(ch) or contact.get("name"), channel=ch,
                               delivery_status="queued", ack_due_at=due)
            db.add(n)
            out.append(n)
    return out


async def acknowledge(db: AsyncSession, inc: BdIncident, actor_user_id: uuid.UUID) -> BdIncident:
    moment = datetime.now(UTC)
    if inc.status in ("open", "escalated"):
        inc.status = "acknowledged"
    inc.acknowledged_by_user_id = actor_user_id
    inc.acknowledged_at = moment
    for n in (await db.execute(select(BdNotification).where(
            BdNotification.org_id == inc.org_id, BdNotification.incident_id == inc.id,
            BdNotification.acknowledged_at.is_(None)))).scalars():
        n.acknowledged_at = moment
        n.acknowledged_by_user_id = actor_user_id
    await audit_service.record(db, org_id=inc.org_id, actor_user_id=actor_user_id,
                               action="bd_incident.acknowledged", entity_type=vocab.AUDIT_ENTITY,
                               entity_id=inc.id)
    return inc


async def escalation_sweep(db: AsyncSession, org_id: uuid.UUID, *, now: datetime | None = None) -> int:
    """Escalate unacknowledged alerts past their ack time to the next chain level."""
    moment = now or datetime.now(UTC)
    count = 0
    open_incs = (await db.execute(select(BdIncident).where(
        BdIncident.org_id == org_id, BdIncident.status.in_(("open", "escalated")),
        BdIncident.acknowledged_at.is_(None)))).scalars().all()
    for inc in open_incs:
        notes = (await db.execute(select(BdNotification).where(
            BdNotification.org_id == org_id, BdNotification.incident_id == inc.id))).scalars().all()
        if not notes:
            continue
        top = max(n.level for n in notes)
        due = [n.ack_due_at for n in notes if n.level == top and n.ack_due_at]
        if due and max(due) <= moment:
            new = await _notify(db, inc, level=top + 1, now=moment)
            if new:
                inc.status = "escalated"
                count += 1
    return count


# ── Feedback, status ─────────────────────────────────────────────────────────────

async def add_feedback(db: AsyncSession, inc: BdIncident, label: str, reason: str,
                       actor_user_id: uuid.UUID) -> BdFeedback:
    if label not in vocab.FEEDBACK_LABELS:
        raise DetectionError(f"label must be one of {sorted(vocab.FEEDBACK_LABELS)}")
    if not reason.strip():
        raise DetectionError("a reason is required")
    fb = BdFeedback(org_id=inc.org_id, incident_id=inc.id, label=label, reason=reason,
                    created_by_user_id=actor_user_id)
    db.add(fb)
    if label in ("false_positive", "benign_expected") and inc.status != "opened_in_agent4":
        inc.status = "false_positive" if label == "false_positive" else "dismissed"
    await audit_service.record(db, org_id=inc.org_id, actor_user_id=actor_user_id,
                               action="bd_incident.feedback", entity_type=vocab.AUDIT_ENTITY,
                               entity_id=inc.id, after={"label": label, "reason": reason})
    return fb


async def get_incident(db: AsyncSession, org_id: uuid.UUID, incident_id: uuid.UUID) -> BdIncident:
    inc = (await db.execute(select(BdIncident).where(
        BdIncident.org_id == org_id, BdIncident.id == incident_id))).scalar_one_or_none()
    if inc is None:
        raise LookupError("alert not found")
    return inc


async def incident_signals(db: AsyncSession, inc: BdIncident) -> list[BdSignal]:
    return list((await db.execute(select(BdSignal).where(
        BdSignal.org_id == inc.org_id, BdSignal.incident_id == inc.id).order_by(BdSignal.occurred_at)
    )).scalars().all())


# ── Canaries ─────────────────────────────────────────────────────────────────────

async def add_canary(db: AsyncSession, org_id: uuid.UUID, kind: str, identifier: str,
                     placed_in: str | None, actor_user_id: uuid.UUID | None) -> BdCanary:
    if kind not in ("record", "db_user", "api_key"):
        raise DetectionError("kind must be record, db_user or api_key")
    c = BdCanary(org_id=org_id, kind=kind, identifier=identifier.strip().lower(), placed_in=placed_in)
    db.add(c)
    await db.flush()
    await audit_service.record(db, org_id=org_id, actor_user_id=actor_user_id,
                               action="bd_canary.added", entity_type="bd_canary", entity_id=c.id,
                               after={"kind": kind, "placed_in": placed_in})
    return c


async def canary_contacted(db: AsyncSession, canary: BdCanary, *, channel: str, detail: str,
                           observed_at: datetime | None = None) -> list[BdIncident]:
    """Mail or a call reached a canary contact: proof the record left the client."""
    moment = observed_at or datetime.now(UTC)
    canary.last_hit_at = moment
    sig = BdSignal(org_id=canary.org_id, detector="canary", rule_id="R10", attack_technique="T1567",
                   severity="critical", score=100.0, stage=vocab.STAGE_EXFILTRATION,
                   title="Canary record contacted outside the client",
                   reason=f"canary {canary.identifier} (placed in {canary.placed_in or 'unknown'}) "
                          f"received {channel}: {detail[:300]}",
                   actor_id=f"canary:{canary.identifier}", object_ref=canary.placed_in,
                   inputs={"channel": channel}, occurred_at=moment)
    db.add(sig)
    await db.flush()
    return await correlate(db, canary.org_id, [sig], now=moment)


# ── Source health and monitoring gaps ────────────────────────────────────────────

async def _touch_health(db, org_id, src: BdSource, events: list[NormalisedEvent], moment: datetime):
    h = await db.get(BdSourceHealth, src.id)
    if h is None:
        h = BdSourceHealth(source_id=src.id, org_id=org_id)
        db.add(h)
    src.last_heartbeat_at = moment
    h.last_batch_at = moment
    if events:
        latest = max(e.occurred_at for e in events)
        if not h.last_event_at or latest > h.last_event_at:
            h.last_event_at = latest
        h.lag_seconds = int((moment - latest).total_seconds())
    h.events_last_hour = (await db.execute(select(func.count()).select_from(BdEvent).where(
        BdEvent.org_id == org_id, BdEvent.source_id == src.id,
        BdEvent.received_at >= moment - timedelta(hours=1)))).scalar_one() + len(events)
    h.gap_alerted_at = None
    h.updated_at = moment


async def health(db: AsyncSession, org_id: uuid.UUID, *, now: datetime | None = None) -> list[dict]:
    moment = now or datetime.now(UTC)
    rows = (await db.execute(select(BdSource, BdSourceHealth).join(
        BdSourceHealth, BdSourceHealth.source_id == BdSource.id, isouter=True).where(
        BdSource.org_id == org_id).order_by(BdSource.name))).all()
    out = []
    for src, h in rows:
        last = (h.last_batch_at if h else None) or src.last_heartbeat_at
        silent = last is None or (moment - last) > timedelta(minutes=vocab.SOURCE_SILENCE_MINUTES)
        out.append({
            "source_id": str(src.id), "name": src.name, "source_kind": src.source_kind,
            "delivery": src.delivery, "enabled": src.enabled, "audit_status": src.audit_status,
            "audit_note": src.audit_note,
            "last_event_at": h.last_event_at.isoformat() if h and h.last_event_at else None,
            "last_batch_at": last.isoformat() if last else None,
            "events_last_hour": h.events_last_hour if h else 0,
            "lag_seconds": h.lag_seconds if h else None,
            "silent": bool(src.enabled and silent),
            "what_we_can_see": can_see(src.source_kind, src.audit_status),
        })
    return out


async def raise_monitoring_gaps(db: AsyncSession, org_id: uuid.UUID, *, now: datetime | None = None) -> list[BdIncident]:
    """A source that went quiet is a signal in itself: an attacker turning auditing off
    looks exactly like this. One gap alert per silence, not one per check."""
    moment = now or datetime.now(UTC)
    raised: list[BdSignal] = []
    for row in await health(db, org_id, now=moment):
        if not row["silent"] or row["last_batch_at"] is None:
            continue           # never-connected sources are an onboarding item, not a gap
        h = await db.get(BdSourceHealth, uuid.UUID(row["source_id"]))
        if h is None or h.gap_alerted_at is not None:
            continue
        h.gap_alerted_at = moment
        sig = BdSignal(org_id=org_id, detector="health", rule_id="H01", attack_technique="T1562",
                       severity="high", score=50.0, stage=vocab.STAGE_IMPACT,
                       title="Monitoring gap: a source stopped sending events",
                       reason=f"{row['name']} has sent nothing since {row['last_batch_at']}; "
                              "auditing may have been switched off",
                       actor_id=f"source:{row['name']}", object_ref=row["name"], occurred_at=moment)
        db.add(sig)
        raised.append(sig)
    await db.flush()
    return await correlate(db, org_id, raised, now=moment) if raised else []


_CAN_SEE = {
    "postgres": ("reads, exports, schema reads, grants and writes on audited PII tables (pgaudit)",
                 "nothing on tables pgaudit does not cover"),
    "sqlserver": ("reads, exports and permission changes on tables in the audit spec",
                  "tables outside the database audit specification"),
    "mysql": ("statements captured by the audit plugin", "detail depends on the plugin edition"),
    "rds": ("Database Activity Streams events", "unsupported engines"),
    "azure_sql": ("native audit events", "anything not enabled in the cloud console"),
    "cloud_sql": ("native audit events", "anything not enabled in the cloud console"),
    "gdrive": ("downloads, shares and logins from Admin Reports", "events can arrive late; detail depends on plan"),
    "m365": ("file access, sharing and sign-ins from the unified audit log", "events can arrive late; detail depends on licence"),
    "salesforce": ("logins and setup changes", "exports and API pulls without Event Monitoring"),
    "crm": ("the vendor's audit log", "often only on top-tier plans"),
    "s3": ("CloudTrail data events", "reads unless data-event logging is on"),
    "hims": ("the underlying database audit log", "the HIMS's own screens unless a custom connector exists"),
    "other": ("what the collector sends", "unknown"),
}


def can_see(kind: str, audit_status: str) -> dict:
    sees, blind = _CAN_SEE.get(kind, _CAN_SEE["other"])
    if audit_status == "off":
        sees = "nothing yet -- auditing is off; only snapshot checks (deletes, drops) can apply"
    return {"can_see": sees, "cannot_see": blind, "audit_status": audit_status}


# ── Retention ────────────────────────────────────────────────────────────────────

async def purge_expired(db: AsyncSession, org_id: uuid.UUID, *, now: datetime | None = None) -> dict:
    """Plan retention: events 90 days, aggregates and signals 13 months. Not scheduled
    automatically; call it from an admin route or a future worker pass."""
    moment = now or datetime.now(UTC)
    ev = await db.execute(delete(BdEvent).where(and_(
        BdEvent.org_id == org_id, BdEvent.occurred_at < moment - timedelta(days=90))))
    ag = await db.execute(delete(BdAggregate).where(and_(
        BdAggregate.org_id == org_id, BdAggregate.hour_start < moment - timedelta(days=396))))
    sg = await db.execute(delete(BdSignal).where(and_(
        BdSignal.org_id == org_id, BdSignal.occurred_at < moment - timedelta(days=396),
        BdSignal.incident_id.is_(None))))
    return {"events": ev.rowcount, "aggregates": ag.rowcount, "signals": sg.rowcount}

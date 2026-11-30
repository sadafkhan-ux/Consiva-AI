"""SLA tracking for DSR cases (prompt §36).

No new scheduling framework. The existing worker loop (app/jobs/worker.py) already
runs continuously and already dispatches Agent 1's due scan schedules on each pass;
this adds one more sweep to that same pass.

A breach is recorded, never hidden: `sla_breached` is set and an audit entry is
written, so an organization can see which cases went past their window and when.
Marking the breach does NOT stop the case -- the obligation to answer does not
expire because the deadline did, so the case stays workable and simply carries the
flag.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.schemas import case
from app.db.models import DsrRequest
from app.db.repositories import dsr_repository
from app.services import audit_service

logger = logging.getLogger(__name__)


# ── Deadline per request type (migration 0065) ───────────────────────────────────
# Consiva's defaults. These are commitments an organisation can change, not legal assertions --
# except the grievance ceiling below, which is the law's outer limit.
DEFAULT_SLA_DAYS = 30
DEFAULT_SLA_DAYS_BY_TYPE: dict[str, int] = {case.GRIEVANCE: 90}
# The longest an organisation may set, where the law fixes one. DPDP Rules 2025, Rule 14: a
# grievance is answered within a period not exceeding ninety days (scheduled to commence on
# 13 May 2027). No other DSR type has a fixed statutory period.
LEGAL_MAX_DAYS: dict[str, int] = {case.GRIEVANCE: 90}
LEGAL_BASIS: dict[str, str] = {
    case.GRIEVANCE: "DPDP Rules 2025, Rule 14: at most 90 days (scheduled to commence 13 May 2027)",
}
MAX_SLA_DAYS = 365


def days_for(request_type: str | None, overrides: dict[str, int] | None = None) -> tuple[int, str]:
    """(days, where the number came from) for one request type."""
    overrides = overrides or {}
    if request_type in overrides:
        return int(overrides[request_type]), "organisation"
    if request_type in DEFAULT_SLA_DAYS_BY_TYPE:
        return DEFAULT_SLA_DAYS_BY_TYPE[request_type], "default"
    return DEFAULT_SLA_DAYS, "default"


def validate_days(request_type: str, sla_days: int) -> None:
    """Refuse a deadline the law does not allow, or a nonsense one."""
    from app.agents.dsr.errors import CaseNotReadyError
    if request_type not in case.CLASSIFIABLE_TYPES:
        raise CaseNotReadyError(f"{request_type!r} is not a DSR request type")
    if not (1 <= sla_days <= MAX_SLA_DAYS):
        raise CaseNotReadyError(f"a deadline must be between 1 and {MAX_SLA_DAYS} days")
    ceiling = LEGAL_MAX_DAYS.get(request_type)
    if ceiling is not None and sla_days > ceiling:
        raise CaseNotReadyError(
            f"a {request_type} deadline cannot exceed {ceiling} days ({LEGAL_BASIS[request_type]})"
        )


def policy_view(overrides: dict[str, int] | None = None) -> list[dict]:
    """Every request type's deadline as it stands for an organisation, for the settings screen."""
    out = []
    for request_type in sorted(case.CLASSIFIABLE_TYPES):
        days, source = days_for(request_type, overrides)
        out.append({
            "request_type": request_type,
            "sla_days": days,
            "source": source,
            "default_days": days_for(request_type, None)[0],
            "legal_max_days": LEGAL_MAX_DAYS.get(request_type),
            "legal_basis": LEGAL_BASIS.get(request_type),
        })
    return out


def apply_deadline(request: DsrRequest, overrides: dict[str, int] | None) -> bool:
    """Set the case's due date from its (new) type: received date + that type's days. Returns
    whether it changed. A closed case keeps its due date, and so does one already recorded as
    breached -- a breach is history, and re-classifying must not erase it."""
    if request.status in case.TERMINAL_STATUSES or request.sla_breached:
        return False
    start = request.received_at or request.created_at
    if start is None or request.due_at is None:
        return False
    days, _ = days_for(request.request_type, overrides)
    due = start + timedelta(days=days)
    if due == request.due_at:
        return False
    request.due_at = due
    return True


def statistics(rows, *, now: datetime | None = None) -> dict:
    """The dashboard's numbers, from (status, request_type, received_at, due_at, closed_at,
    sla_breached) rows. Pure."""
    moment = now or datetime.now(UTC)
    week = moment + timedelta(days=7)
    by_status: dict[str, int] = {}
    by_type: dict[str, int] = {}
    open_count = overdue = due_this_week = breached = 0
    close_days: list[float] = []
    closed_on_time = closed_late = 0
    for status, request_type, received_at, due_at, closed_at, sla_breached in rows:
        by_status[status] = by_status.get(status, 0) + 1
        by_type[request_type] = by_type.get(request_type, 0) + 1
        if sla_breached:
            breached += 1
        if status in case.TERMINAL_STATUSES:
            if closed_at and received_at:
                close_days.append((closed_at - received_at).total_seconds() / 86400)
            if closed_at and due_at:
                if closed_at <= due_at:
                    closed_on_time += 1
                else:
                    closed_late += 1
            continue
        open_count += 1
        if due_at and due_at < moment:
            overdue += 1
        elif due_at and due_at <= week:
            due_this_week += 1
    total = len(rows)
    return {
        "total": total,
        "open": open_count,
        "closed": total - open_count,
        "completed": by_status.get(case.COMPLETED, 0),
        "partially_completed": by_status.get(case.PARTIALLY_COMPLETED, 0),
        "rejected": by_status.get(case.REJECTED, 0),
        "cancelled": by_status.get(case.CANCELLED, 0),
        "overdue": overdue,
        "due_within_7_days": due_this_week,
        "sla_breached": breached,
        "closed_on_time": closed_on_time,
        "closed_late": closed_late,
        "average_days_to_close": round(sum(close_days) / len(close_days), 1) if close_days else None,
        "by_status": dict(sorted(by_status.items())),
        "by_type": dict(sorted(by_type.items())),
    }


def remaining(request: DsrRequest, *, now: datetime | None = None):
    """Time left before the response is due. Negative once overdue."""
    return request.due_at - (now or datetime.now(UTC))


def is_overdue(request: DsrRequest, *, now: datetime | None = None) -> bool:
    if request.status in case.TERMINAL_STATUSES:
        return False
    return (now or datetime.now(UTC)) > request.due_at


def sla_view(request: DsrRequest, *, now: datetime | None = None) -> dict:
    """What the UI shows for this case's SLA. One source of truth for the numbers,
    so the frontend never computes its own deadline (§33)."""
    moment = now or datetime.now(UTC)
    left = remaining(request, now=moment)
    return {
        "received_at": request.received_at.isoformat() if request.received_at else None,
        "due_at": request.due_at.isoformat(),
        # The days this case's type is given, when the received date is known.
        "sla_days": (
            (request.due_at - request.received_at).days if request.received_at else None
        ),
        "remaining_seconds": int(left.total_seconds()),
        "overdue": is_overdue(request, now=moment),
        "breached": bool(request.sla_breached),
        "escalated": request.escalated_at is not None,
        "closed": request.status in case.TERMINAL_STATUSES,
    }


async def sweep_overdue(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Flag every case that has passed its due date. Returns how many were newly
    flagged, for the worker to log.

    Called from the worker's poll loop, so it runs for every tenant -- which is why
    `list_overdue_requests` is the one repository function without an org filter.
    """
    moment = now or datetime.now(UTC)
    overdue = await dsr_repository.list_overdue_requests(db)
    flagged = 0
    for request in overdue:
        if request.sla_breached or request.status in case.TERMINAL_STATUSES:
            continue
        request.sla_breached = True
        flagged += 1
        await db.flush()
        await audit_service.record(
            db,
            org_id=request.org_id,
            actor_user_id=None,
            action=case.AUDIT_SLA_BREACHED,
            entity_type=case.AUDIT_ENTITY,
            entity_id=request.id,
            before={"sla_breached": False},
            after={
                "sla_breached": True,
                "due_at": request.due_at.isoformat(),
                "status_at_breach": request.status,
                "overdue_by_seconds": int((moment - request.due_at).total_seconds()),
            },
        )
        logger.warning(
            "DSR case %s passed its SLA (due %s, status %s)",
            request.reference, request.due_at.isoformat(), request.status,
        )
    return flagged

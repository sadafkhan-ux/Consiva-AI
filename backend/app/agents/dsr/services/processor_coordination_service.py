"""Passing an erasure or correction on to the processors who received the data (migration 0067).

When a person's record is deleted or corrected in the organisation's own systems, the copies held
by its Data Processors (a mail provider, a CRM vendor, a payment gateway) must be deleted or
corrected too. The agent has no access to a vendor's systems, so each processor becomes a TRACKED
TASK: who must act, on what, whether they were told, and whether they confirmed.

WHERE TASKS COME FROM
---------------------
Only from facts: a mutating action that was executed AND verified by reading it back, in a table
the organisation's APPROVED processing record says is shared with a processor
(processing_context_service, Agent 2's ROPA read only). No verified change, no task. No approved
record naming a processor, no task -- and the letter says the recipients were not documented.

THE RULES
---------
  * pending        -> nobody has told the processor yet. Blocks completion.
  * notified       -> they were asked (how / to whom is recorded). Allowed to complete; the letter
                      says they were asked.
  * confirmed      -> they confirmed they acted (the evidence is recorded).
  * not_applicable -> a person explains why this processor does not hold the data after all.
Generation is idempotent: one task per processor and operation per case.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.errors import CaseNotReadyError, DsrNotFoundError
from app.agents.dsr.schemas import case
from app.agents.dsr.services import processing_context_service
from app.db.models import DsrRequest
from app.db.repositories import dsr_repository
from app.services import audit_service

PENDING, NOTIFIED, CONFIRMED, NOT_APPLICABLE = "pending", "notified", "confirmed", "not_applicable"
STATUSES = frozenset({PENDING, NOTIFIED, CONFIRMED, NOT_APPLICABLE})
MIN_NOTE = 10
AUDIT_TASKS_CREATED = "dsr.processor_tasks_created"
AUDIT_TASK_UPDATED = "dsr.processor_task_updated"

_OPERATION_FOR = {
    case.OP_DELETE_RECORD: "erase",
    case.OP_ANONYMIZE_FIELD: "erase",
    case.OP_UPDATE_FIELD: "correct",
}


def verified_changes(actions, executions) -> dict[tuple[str, str], str]:
    """{(source, table): 'erase' | 'correct'} for every change that was executed and verified."""
    action_by_id = {a.id: a for a in actions}
    out: dict[tuple[str, str], str] = {}
    for execution in executions:
        if execution.verification_status != "passed":
            continue
        action = action_by_id.get(execution.action_id)
        if action is None or action.operation not in _OPERATION_FOR:
            continue
        key = (action.source_name, (action.table_name or "").lower())
        # An erasure outranks a correction of the same table.
        if out.get(key) != "erase":
            out[key] = _OPERATION_FOR[action.operation]
    return out


async def generate_tasks(
    db: AsyncSession, request: DsrRequest, *, actor_user_id: uuid.UUID | None = None,
) -> list:
    """Create the missing tasks for this case (idempotent) and return all of them."""
    if request.request_type not in case.MUTATING_TYPES:
        return []
    plan = await dsr_repository.get_current_plan(db, request.id, request.org_id)
    actions = await dsr_repository.list_actions(db, plan.id, request.org_id) if plan else []
    executions = await dsr_repository.list_executions(db, request.id, request.org_id)
    changes = verified_changes(actions, executions)
    if not changes:
        return []
    existing = await dsr_repository.list_processor_tasks(db, request.id, request.org_id)
    have = {(t.processor_name, t.operation) for t in existing}

    evidence = [
        e for e in await dsr_repository.list_evidence(db, request.id, request.org_id)
        if (e.source_name, (e.table_name or "").lower()) in changes
    ]
    context = await processing_context_service.context_for_case(db, request, evidence)
    created = []
    for activity in context["activities"]:
        operations = {changes[(activity["source"], t)] for t in activity["tables"]}
        operation = "erase" if "erase" in operations else "correct"
        recipients = [
            {"name": p["name"], "role": p["role"], "data_shared": p["data_shared"]}
            for p in activity["processors"]
        ] + [{"name": n, "role": None, "data_shared": []} for n in activity["other_recipients"]]
        for recipient in recipients:
            key = (recipient["name"], operation)
            if key in have:
                continue
            have.add(key)
            created.append(await dsr_repository.add_processor_task(
                db, org_id=request.org_id, request_id=request.id,
                processor_name=recipient["name"][:200], processor_role=recipient["role"],
                operation=operation, data_shared=list(recipient["data_shared"]),
                tables=list(activity["tables"]), ropa_record_id=uuid.UUID(activity["ropa_record_id"]),
                status=PENDING,
            ))
    if created:
        await audit_service.record(
            db, org_id=request.org_id, actor_user_id=actor_user_id, action=AUDIT_TASKS_CREATED,
            entity_type=case.AUDIT_ENTITY, entity_id=request.id,
            after={"tasks": [{"processor": t.processor_name, "operation": t.operation} for t in created]},
        )
    return existing + created


async def update_task(
    db: AsyncSession,
    request: DsrRequest,
    task_id: uuid.UUID,
    *,
    status: str,
    contact: str | None,
    note: str | None,
    actor_user_id: uuid.UUID,
    now: datetime | None = None,
):
    """Record that a processor was told, confirmed, or does not apply -- with the evidence."""
    if status not in STATUSES - {PENDING}:
        raise CaseNotReadyError(f"status must be one of {sorted(STATUSES - {PENDING})}")
    task = await dsr_repository.get_processor_task(db, task_id, request.id, request.org_id)
    if task is None:
        raise DsrNotFoundError(f"processor task {task_id} not found on case {request.reference}")
    note = (note or "").strip()
    contact = (contact or "").strip() or None
    if status == NOTIFIED and not (contact or len(note) >= MIN_NOTE):
        raise CaseNotReadyError(
            "Say how the processor was told: the contact (email, ticket) or a note of at least "
            f"{MIN_NOTE} characters."
        )
    if status in (CONFIRMED, NOT_APPLICABLE) and len(note) < MIN_NOTE:
        what = "what the processor confirmed" if status == CONFIRMED else "why this processor does not apply"
        raise CaseNotReadyError(f"Describe {what} in at least {MIN_NOTE} characters.")
    moment = now or datetime.now(UTC)
    before = task.status
    task.status = status
    task.contact = contact or task.contact
    task.note = note or task.note
    if status == NOTIFIED and task.notified_at is None:
        task.notified_at = moment
    if status == CONFIRMED:
        task.confirmed_at = moment
        task.notified_at = task.notified_at or moment
    task.decided_by_user_id = actor_user_id
    task.updated_at = moment
    await db.flush()
    await audit_service.record(
        db, org_id=request.org_id, actor_user_id=actor_user_id, action=AUDIT_TASK_UPDATED,
        entity_type=case.AUDIT_ENTITY, entity_id=request.id,
        before={"task_id": str(task.id), "status": before},
        after={"task_id": str(task.id), "processor": task.processor_name, "status": status, "note": note or None},
    )
    return task


def pending(tasks) -> list:
    return [t for t in tasks if t.status == PENDING]


def facts(tasks) -> list[dict]:
    return [{
        "type": "processor_task",
        "processor": t.processor_name,
        "operation": t.operation,
        "status": t.status,
        "task_id": str(t.id),
    } for t in tasks]


def letter_lines(tasks) -> list[str]:
    shown = [t for t in tasks if t.status != NOT_APPLICABLE]
    if not shown:
        return []
    lines = ["", "Organisations that received this data from us:"]
    for t in shown:
        verb, done = ("delete", "deleted") if t.operation == "erase" else ("correct", "corrected")
        if t.status == CONFIRMED:
            lines.append(f"  - {t.processor_name}: has confirmed that your data was {done}.")
        else:
            lines.append(f"  - {t.processor_name}: we have asked them to {verb} your data.")
    return lines


def task_view(t) -> dict:
    return {
        "id": str(t.id),
        "processor_name": t.processor_name,
        "processor_role": t.processor_role,
        "operation": t.operation,
        "data_shared": list(t.data_shared or []),
        "tables": list(t.tables or []),
        "status": t.status,
        "contact": t.contact,
        "note": t.note,
        "notified_at": t.notified_at.isoformat() if t.notified_at else None,
        "confirmed_at": t.confirmed_at.isoformat() if t.confirmed_at else None,
        "updated_at": t.updated_at.isoformat() if getattr(t, "updated_at", None) else None,
    }

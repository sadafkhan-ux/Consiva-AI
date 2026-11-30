"""Passing an erasure or correction on to the processors who received the data (migration 0067).

  * a task is created for every processor the approved processing record names, for a table where
    a change was executed AND verified -- never for an unverified or a read-only action
  * generation is idempotent
  * a case cannot be completed while a processor has not been told; once told it can, and the
    letter says who was asked and who confirmed
  * telling, confirming and ruling out a processor each need their evidence, and are audited
  * a letter drafted before a task changed must be drafted again

Synthetic data and in-memory fakes only.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agents.dsr.errors import CaseNotReadyError
from app.agents.dsr.schemas import case
from app.agents.dsr.services import processor_coordination_service as pcs
from app.agents.dsr.services import response_service
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from app.db.repositories import dsr_repository
from tests.test_dsr_end_to_end import NOW, ORG, USER, FakeDB, _open_case, world  # noqa: F401
from tests.test_dsr_processing_context import ropa

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")


@pytest.fixture
def deleted(world, monkeypatch):
    """A deletion case at RESPONSE_PENDING whose customers row was deleted and verified."""
    async def zero(*a, **k):
        return 0
    monkeypatch.setattr(dsr_repository, "purge_evidence_pushes", zero)

    async def make(*, verified=True, operation=case.OP_DELETE_RECORD, table="customers"):
        request = await _open_case("Delete my personal information.")
        request.status = case.RESPONSE_PENDING
        world.evidence.append(SimpleNamespace(
            id=uuid.uuid4(), request_id=request.id, source_name="crm", table_name=table,
            matched_column="email", match_type="exact", record_snapshot={"email": "a@b.com"},
        ))
        plan = SimpleNamespace(id=uuid.uuid4(), request_id=request.id, status="approved")
        world.plans.append(plan)
        action = SimpleNamespace(
            id=uuid.uuid4(), plan_id=plan.id, request_id=request.id, source_name="crm",
            table_name=table, operation=operation, status="executed", requires_approval=True,
        )
        world.actions.append(action)
        world.executions.append(SimpleNamespace(
            id=uuid.uuid4(), request_id=request.id, action_id=action.id, status="verified",
            verification_status="passed" if verified else "failed", rows_affected=1, error_code=None,
        ))
        world.ropa_records.append(ropa())
        return request
    return make


# ── Which changes create tasks ───────────────────────────────────────────────────

def test_only_verified_writes_count_as_changes():
    a_del = SimpleNamespace(id=1, source_name="crm", table_name="customers", operation=case.OP_DELETE_RECORD)
    a_upd = SimpleNamespace(id=2, source_name="crm", table_name="orders", operation=case.OP_UPDATE_FIELD)
    a_read = SimpleNamespace(id=3, source_name="crm", table_name="logs", operation=case.OP_DISCLOSE)
    a_unverified = SimpleNamespace(id=4, source_name="crm", table_name="notes", operation=case.OP_DELETE_RECORD)
    executions = [
        SimpleNamespace(action_id=1, verification_status="passed"),
        SimpleNamespace(action_id=2, verification_status="passed"),
        SimpleNamespace(action_id=3, verification_status="passed"),
        SimpleNamespace(action_id=4, verification_status="failed"),
    ]
    changes = pcs.verified_changes([a_del, a_upd, a_read, a_unverified], executions)
    assert changes == {("crm", "customers"): "erase", ("crm", "orders"): "correct"}


@pytest.mark.asyncio
async def test_a_verified_deletion_creates_a_task_for_each_processor(world, deleted):
    request = await deleted()
    tasks = await pcs.generate_tasks(FakeDB(), request, actor_user_id=USER)
    assert [(t.processor_name, t.operation, t.status) for t in tasks] == [("MailCo", "erase", "pending")]
    assert tasks[0].data_shared == ["email"]
    assert any(a["action"] == pcs.AUDIT_TASKS_CREATED for a in world.audit)


@pytest.mark.asyncio
async def test_generation_is_idempotent(world, deleted):
    request = await deleted()
    await pcs.generate_tasks(FakeDB(), request)
    await pcs.generate_tasks(FakeDB(), request)
    assert len(world.processor_tasks) == 1


@pytest.mark.asyncio
async def test_an_unverified_change_creates_no_task(world, deleted):
    request = await deleted(verified=False)
    assert await pcs.generate_tasks(FakeDB(), request) == []


@pytest.mark.asyncio
async def test_an_access_request_never_creates_tasks(world):
    request = await _open_case("Show me my personal data.")
    assert await pcs.generate_tasks(FakeDB(), request) == []


# ── Completion ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_case_cannot_close_while_a_processor_has_not_been_told(world, deleted):
    request = await deleted()
    await response_service.build_response(FakeDB(), request)
    with pytest.raises(CaseNotReadyError, match="MailCo"):
        await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())
    assert request.status == case.RESPONSE_PENDING


@pytest.mark.asyncio
async def test_once_told_the_case_closes_and_the_letter_says_they_were_asked(world, deleted):
    request = await deleted()
    [task] = await pcs.generate_tasks(FakeDB(), request)
    await dsr_routes.update_processor_task(
        request_id=request.id, task_id=task.id,
        payload=dsr_routes.ProcessorTaskUpdate(status="notified", contact="privacy@mailco.example"),
        user=ADMIN, db=FakeDB(),
    )
    response = await response_service.build_response(FakeDB(), request)
    response.created_at = datetime.now(UTC) + timedelta(minutes=5)   # drafted after the task changed
    assert "MailCo: we have asked them to delete your data" in response.body_text

    closed = await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())
    assert closed["status"] == case.COMPLETED


@pytest.mark.asyncio
async def test_a_letter_drafted_before_a_task_changed_must_be_drafted_again(world, deleted):
    request = await deleted()
    response = await response_service.build_response(FakeDB(), request)
    response.created_at = NOW - timedelta(minutes=5)
    [task] = world.processor_tasks
    await pcs.update_task(
        FakeDB(), request, task.id, status="notified", contact="privacy@mailco.example", note=None,
        actor_user_id=USER, now=NOW,
    )
    with pytest.raises(CaseNotReadyError, match="Draft the response again"):
        await dsr_routes.complete_case(request_id=request.id, user=ADMIN, db=FakeDB())


@pytest.mark.asyncio
async def test_a_confirmed_processor_is_reported_as_confirmed(world, deleted):
    request = await deleted()
    [task] = await pcs.generate_tasks(FakeDB(), request)
    await pcs.update_task(
        FakeDB(), request, task.id, status="confirmed", contact=None,
        note="MailCo ticket #4411 confirms the contact was deleted", actor_user_id=USER,
    )
    response = await response_service.build_response(FakeDB(), request)
    assert "MailCo: has confirmed that your data was deleted" in response.body_text
    assert task.notified_at is not None and task.confirmed_at is not None


@pytest.mark.asyncio
async def test_a_ruled_out_processor_is_left_out_of_the_letter(world, deleted):
    request = await deleted()
    [task] = await pcs.generate_tasks(FakeDB(), request)
    await pcs.update_task(
        FakeDB(), request, task.id, status="not_applicable", contact=None,
        note="MailCo only ever received the newsletter list, not this table", actor_user_id=USER,
    )
    response = await response_service.build_response(FakeDB(), request)
    assert "MailCo" not in response.body_text


# ── Evidence for each step ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("status, contact, note, message", [
    ("notified", None, "told", "how the processor was told"),
    ("confirmed", None, "ok", "what the processor confirmed"),
    ("not_applicable", None, "n/a", "why this processor does not apply"),
])
async def test_each_step_needs_its_evidence(world, deleted, status, contact, note, message):
    request = await deleted()
    [task] = await pcs.generate_tasks(FakeDB(), request)
    with pytest.raises(CaseNotReadyError, match=message):
        await pcs.update_task(
            FakeDB(), request, task.id, status=status, contact=contact, note=note, actor_user_id=USER,
        )
    assert task.status == "pending"


@pytest.mark.asyncio
async def test_a_task_update_is_audited(world, deleted):
    request = await deleted()
    [task] = await pcs.generate_tasks(FakeDB(), request)
    await pcs.update_task(
        FakeDB(), request, task.id, status="notified", contact="privacy@mailco.example", note=None,
        actor_user_id=USER,
    )
    updates = [a for a in world.audit if a["action"] == pcs.AUDIT_TASK_UPDATED]
    assert updates[-1]["before"]["status"] == "pending" and updates[-1]["after"]["status"] == "notified"


@pytest.mark.asyncio
async def test_the_api_lists_tasks(world, deleted):
    request = await deleted()
    rows = await dsr_routes.list_processor_tasks(request_id=request.id, user=ADMIN, db=FakeDB())
    assert [(r["processor_name"], r["status"]) for r in rows] == [("MailCo", "pending")]

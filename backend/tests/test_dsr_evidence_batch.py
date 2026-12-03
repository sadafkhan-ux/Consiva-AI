"""Batch push (2026-11-30): Consiva's integration hub searches every connected source for one
case and pushes them together. One search run per source, ONE plan with every source's grant,
all-or-nothing on the gate, the subject and the limits."""

import pytest
from tests.test_dsr_evidence_push import NOW, USER, _DB, _install, World, make_push, make_request

from app.agents.dsr.errors import CaseNotReadyError
from app.agents.dsr.schemas import case
from app.services import dsr_run_service


def _second_source():
    return make_push(
        source_name="billing-db",
        tables=[{
            "table_name": "invoices", "match_count": 2, "columns": ["id", "customer_email"],
            "identifier_columns": {"customer_email": "email"}, "record_key_columns": ["id"],
            "rows": [{"id": 1, "customer_email": "a@b.com"}, {"id": 2, "customer_email": "a@b.com"}],
        }],
    )


@pytest.fixture
def world(monkeypatch):
    w = World()
    _install(monkeypatch, w)
    return w


@pytest.mark.asyncio
async def test_one_run_per_source_and_one_plan_covering_both(world):
    request = make_request(request_type=case.DELETION)
    runs, plan, actions = await dsr_run_service.ingest_pushed_batch(
        _DB(), request, [make_push(), _second_source()], actor_user_id=USER, now=NOW,
    )
    assert [r.source_name for r in runs] == ["legacy-crm", "billing-db"]
    assert [r.match_count for r in runs] == [1, 2]
    assert plan is not None and len(world.plans) == 1
    # Every pushed record gets an action, whichever source it came from.
    assert sorted(a.table_name for a in actions) == ["customers", "invoices", "invoices"]
    assert all(a.data_source_id is None and a.requires_approval for a in actions)
    assert request.status in (case.APPROVAL_REQUIRED, case.APPROVED)


@pytest.mark.asyncio
async def test_a_source_with_no_match_is_recorded_and_the_rest_still_plan(world):
    request = make_request(request_type=case.ACCESS)
    empty = make_push(source_name="hr-db", tables=[])
    runs, plan, _actions = await dsr_run_service.ingest_pushed_batch(
        _DB(), request, [make_push(), empty], actor_user_id=USER, now=NOW,
    )
    assert {r.source_name: r.status for r in runs} == {"legacy-crm": "completed", "hr-db": "no_match"}
    assert plan is not None


@pytest.mark.asyncio
async def test_a_wrong_subject_in_any_source_stores_nothing(world):
    request = make_request()
    other = make_push(source_name="billing-db", subject={"email": "someone@else.com"})
    with pytest.raises(CaseNotReadyError):
        await dsr_run_service.ingest_pushed_batch(
            _DB(), request, [make_push(), other], actor_user_id=USER, now=NOW,
        )
    assert world.search_runs == [] and world.evidence == []


@pytest.mark.asyncio
async def test_a_source_named_twice_or_an_empty_batch_is_refused(world):
    request = make_request()
    with pytest.raises(CaseNotReadyError, match="twice"):
        await dsr_run_service.ingest_pushed_batch(
            _DB(), request, [make_push(), make_push()], actor_user_id=USER, now=NOW,
        )
    with pytest.raises(CaseNotReadyError, match="at least one"):
        await dsr_run_service.ingest_pushed_batch(_DB(), request, [], actor_user_id=USER, now=NOW)


@pytest.mark.asyncio
async def test_truncated_in_any_source_routes_the_case_to_review(world):
    request = make_request()
    cut = _second_source().model_copy(update={"truncated": True})
    runs, plan, actions = await dsr_run_service.ingest_pushed_batch(
        _DB(), request, [make_push(), cut], actor_user_id=USER, now=NOW,
    )
    assert plan is None and actions == []
    assert request.status == case.REVIEW_REQUIRED

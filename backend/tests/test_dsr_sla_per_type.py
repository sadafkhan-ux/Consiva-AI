"""Response deadlines per request type (migration 0065).

  * a grievance gets its own period (90 days, the DPDP Rules 2025 Rule 14 ceiling), not the
    default 30 days, and an organisation can never set it above 90
  * every other type keeps the 30-day default unless the organisation sets its own
  * the due date follows the type when a case is classified or re-classified, but a breach
    already recorded, or a closed case, keeps its date
  * the settings are admin-only and audited

Synthetic data and in-memory fakes only.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.agents.dsr.errors import AdminRequiredError, CaseNotReadyError
from app.agents.dsr.schemas import case
from app.agents.dsr.services import case_service, sla_service
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from app.db.repositories import dsr_repository
from tests.test_dsr_end_to_end import NOW, ORG, USER, FakeDB, world  # noqa: F401

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")
MEMBER = CurrentUser(user_id=str(USER), org_id=str(ORG), role="member")


async def _open(world, text):
    out = await dsr_routes.create_request(
        payload=dsr_routes.DsrCreate(raw_request=text, requester_email=f"p{len(world.requests)}@x.com"),
        user=ADMIN, db=FakeDB(),
    )
    return world.requests[next(r for r in world.requests if str(r) == out["id"])]


# ── Defaults ─────────────────────────────────────────────────────────────────────

def test_a_grievance_defaults_to_ninety_days_and_everything_else_to_thirty():
    assert sla_service.days_for(case.GRIEVANCE) == (90, "default")
    for rtype in case.CLASSIFIABLE_TYPES - {case.GRIEVANCE}:
        assert sla_service.days_for(rtype) == (30, "default")


def test_an_organisations_own_deadline_wins_for_that_type_only():
    overrides = {case.DELETION: 15}
    assert sla_service.days_for(case.DELETION, overrides) == (15, "organisation")
    assert sla_service.days_for(case.ACCESS, overrides) == (30, "default")


def test_a_grievance_deadline_can_never_exceed_the_legal_ceiling():
    with pytest.raises(CaseNotReadyError, match="cannot exceed 90 days"):
        sla_service.validate_days(case.GRIEVANCE, 91)
    sla_service.validate_days(case.GRIEVANCE, 45)          # shorter is the organisation's choice
    sla_service.validate_days(case.ACCESS, 120)             # no statutory period for access


@pytest.mark.parametrize("rtype, days", [("bogus", 10), (case.ACCESS, 0), (case.ACCESS, 400)])
def test_nonsense_deadlines_are_refused(rtype, days):
    with pytest.raises(CaseNotReadyError):
        sla_service.validate_days(rtype, days)


def test_the_policy_view_names_the_legal_basis_where_there_is_one():
    rows = {r["request_type"]: r for r in sla_service.policy_view({case.ACCESS: 20})}
    assert rows[case.GRIEVANCE]["legal_max_days"] == 90
    assert "Rule 14" in rows[case.GRIEVANCE]["legal_basis"]
    assert rows[case.ACCESS]["sla_days"] == 20 and rows[case.ACCESS]["source"] == "organisation"
    assert rows[case.ACCESS]["legal_max_days"] is None


# ── The due date follows the type ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_grievance_opened_through_the_api_is_due_in_ninety_days(world):
    request = await _open(world, "I have a grievance about how my data was handled")
    assert request.request_type == case.GRIEVANCE
    assert request.due_at - request.received_at == timedelta(days=90)


@pytest.mark.asyncio
async def test_an_access_request_keeps_thirty_days(world):
    request = await _open(world, "Show me my personal data.")
    assert request.due_at - request.received_at == timedelta(days=30)


@pytest.mark.asyncio
async def test_the_organisations_deadline_is_used_at_intake(world):
    world.sla_overrides = {case.DELETION: 10}
    request = await _open(world, "Delete my personal information.")
    assert request.due_at - request.received_at == timedelta(days=10)


@pytest.mark.asyncio
async def test_reclassifying_moves_the_due_date_with_the_type(world):
    request = await _open(world, "Hello, please help")             # unclear -> other, 30 days
    assert request.due_at - request.received_at == timedelta(days=30)

    await dsr_routes.classify(
        request_id=request.id, payload=dsr_routes.ClassifyRequest(override_type="grievance"),
        user=ADMIN, db=FakeDB(),
    )
    assert request.due_at - request.received_at == timedelta(days=90)
    moved = [a for a in world.audit if a["action"] == case.AUDIT_CLASSIFIED and "due_at_before" in a["after"]]
    assert moved, "a moved deadline is written to the audit trail"


def test_a_recorded_breach_or_a_closed_case_keeps_its_due_date():
    breached = SimpleNamespace(
        status=case.REVIEW_REQUIRED, sla_breached=True, request_type=case.GRIEVANCE,
        received_at=NOW, created_at=NOW, due_at=NOW + timedelta(days=30),
    )
    assert sla_service.apply_deadline(breached, {}) is False
    closed = SimpleNamespace(
        status=case.COMPLETED, sla_breached=False, request_type=case.GRIEVANCE,
        received_at=NOW, created_at=NOW, due_at=NOW + timedelta(days=30),
    )
    assert sla_service.apply_deadline(closed, {}) is False


@pytest.mark.asyncio
async def test_a_caller_that_passes_no_policy_keeps_the_intake_due_date(world):
    request, _ = await case_service.create_case(
        FakeDB(), org_id=ORG, raw_request="I have a complaint", requester_email="c@x.com",
        created_by_user_id=USER, now=NOW,
    )
    await case_service.classify_case(FakeDB(), request, actor_user_id=USER)
    assert request.due_at == NOW + timedelta(days=30)


# ── Settings API ─────────────────────────────────────────────────────────────────

@pytest.fixture
def settings(world, monkeypatch):
    async def upsert(db, *, org_id, request_type, sla_days, updated_by_user_id):
        if sla_days is None:
            world.sla_overrides.pop(request_type, None)
        else:
            world.sla_overrides[request_type] = sla_days
    monkeypatch.setattr(dsr_repository, "upsert_sla_setting", upsert)
    return world


@pytest.mark.asyncio
async def test_an_admin_can_set_and_reset_a_types_deadline(settings):
    rows = await dsr_routes.set_sla_policy(
        payload=dsr_routes.SlaSettingIn(request_type="deletion", sla_days=14), user=ADMIN, db=FakeDB(),
    )
    assert {r["request_type"]: r["sla_days"] for r in rows}["deletion"] == 14
    assert any(a["action"] == "dsr.sla_setting_changed" for a in settings.audit)

    rows = await dsr_routes.set_sla_policy(
        payload=dsr_routes.SlaSettingIn(request_type="deletion", sla_days=None), user=ADMIN, db=FakeDB(),
    )
    assert {r["request_type"]: r["source"] for r in rows}["deletion"] == "default"


@pytest.mark.asyncio
async def test_only_an_admin_may_change_a_deadline(settings):
    with pytest.raises(AdminRequiredError):
        await dsr_routes.set_sla_policy(
            payload=dsr_routes.SlaSettingIn(request_type="access", sla_days=10), user=MEMBER, db=FakeDB(),
        )


@pytest.mark.asyncio
async def test_the_api_refuses_a_grievance_deadline_over_ninety_days(settings):
    with pytest.raises(CaseNotReadyError, match="cannot exceed 90"):
        await dsr_routes.set_sla_policy(
            payload=dsr_routes.SlaSettingIn(request_type="grievance", sla_days=120), user=ADMIN, db=FakeDB(),
        )
    assert "grievance" not in settings.sla_overrides

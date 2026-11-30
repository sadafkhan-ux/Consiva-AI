"""Smaller DSR gaps closed on 30 Nov 2026.

  * completion requests ("my address is missing") are corrections under DPDP s.12, not "unclear"
  * every case states the DPDP provision it is handled under; export is access, not a separate
    portability right
  * the statistics behind the dashboard

Synthetic data only.
"""

from datetime import timedelta

import pytest

from app.agents.dsr.rules import request_classifier as rc
from app.agents.dsr.schemas import case
from app.agents.dsr.services import sla_service
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from app.db.repositories import dsr_repository
from tests.test_dsr_end_to_end import NOW, ORG, USER, FakeDB, _open_case, world  # noqa: F401

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")


@pytest.mark.parametrize("text", [
    "Please complete my profile",
    "My address is missing",
    "My phone number is incomplete",
    "Add my missing date of birth",
    "My details are incomplete in your records",
])
def test_completion_requests_are_corrections(text):
    assert rc.classify(text).request_type == case.CORRECTION


@pytest.mark.parametrize("text", ["Some pages are missing from your site", "Your form is incomplete"])
def test_missing_things_that_are_not_personal_data_are_not_corrections(text):
    assert rc.classify(text).request_type != case.CORRECTION


def test_every_classifiable_right_names_its_provision():
    for rtype in case.CLASSIFIABLE_TYPES - {case.OTHER}:
        assert "DPDP Act 2023" in case.LEGAL_BASIS[rtype], rtype
    assert "portability is not a separate right" in case.LEGAL_BASIS[case.EXPORT]
    assert "s.14" in case.LEGAL_BASIS[case.NOMINATION]
    assert "s.12(1)-(2): correction, completion and updating" in case.LEGAL_BASIS[case.CORRECTION]


@pytest.mark.asyncio
async def test_the_case_view_shows_the_legal_basis(world):
    request = await _open_case("Show me my personal data.")
    view = await dsr_routes.get_request(request_id=request.id, user=ADMIN, db=FakeDB())
    assert view["legal_basis"].startswith("DPDP Act 2023, s.11")


def _row(status, rtype, received_days_ago, due_in_days, closed_days_ago=None, breached=False):
    received = NOW - timedelta(days=received_days_ago)
    return (
        status, rtype, received, NOW + timedelta(days=due_in_days),
        NOW - timedelta(days=closed_days_ago) if closed_days_ago is not None else None, breached,
    )


def test_statistics_count_open_overdue_and_closing_time():
    rows = [
        _row(case.REVIEW_REQUIRED, case.ACCESS, 40, -10, breached=True),     # open, overdue
        _row(case.SEARCHING, case.DELETION, 25, 5),                           # open, due this week
        _row(case.CLASSIFIED, case.GRIEVANCE, 1, 89),                         # open, not due soon
        _row(case.COMPLETED, case.ACCESS, 20, 10, closed_days_ago=10),        # closed in 10 days, on time
        _row(case.REJECTED, case.CORRECTION, 50, -20, closed_days_ago=10),    # closed in 40 days, late
    ]
    stats = sla_service.statistics(rows, now=NOW)
    assert stats["total"] == 5 and stats["open"] == 3 and stats["closed"] == 2
    assert stats["overdue"] == 1 and stats["due_within_7_days"] == 1
    assert stats["sla_breached"] == 1
    assert stats["closed_on_time"] == 1 and stats["closed_late"] == 1
    assert stats["average_days_to_close"] == 25.0
    assert stats["by_type"][case.ACCESS] == 2 and stats["completed"] == 1 and stats["rejected"] == 1


def test_statistics_of_nothing():
    stats = sla_service.statistics([], now=NOW)
    assert stats["total"] == 0 and stats["average_days_to_close"] is None


@pytest.mark.asyncio
async def test_the_stats_endpoint(monkeypatch):
    async def rows(db, org_id, *, since=None):
        assert org_id == ORG
        return [_row(case.COMPLETED, case.ACCESS, 5, 25, closed_days_ago=1)]
    monkeypatch.setattr(dsr_repository, "case_rows_for_stats", rows)
    out = await dsr_routes.dsr_statistics(days=30, user=ADMIN, db=FakeDB())
    assert out["total"] == 1 and out["window_days"] == 30

"""An access answer says how the data is used and who receives it (DPDP s.11(1)), from the
organisation's APPROVED processing records (Agent 2's ROPA, read only).

  * a found record's table is matched to the approved processing activity that covers it
  * the letter lists the purpose, kinds of data, retention and every processor / recipient
  * a draft (unapproved) ROPA record is never told to the person as fact
  * a table no approved record covers is reported as undocumented, never invented
  * the newest approved version of an activity is the one used
  * a deletion letter does not carry the section

Synthetic data and in-memory fakes only.
"""

import uuid
from types import SimpleNamespace

import pytest

from app.agents.dsr.services import processing_context_service as pcs
from app.api.v1.routes import dsr as dsr_routes
from app.core.security import CurrentUser
from tests.test_dsr_end_to_end import (  # noqa: F401
    ORG,
    USER,
    FakeConnector,
    FakeDB,
    _open_case,
    _search,
    _use_connector,
    _verify,
    match,
    world,
)

ADMIN = CurrentUser(user_id=str(USER), org_id=str(ORG), role="admin")


def ropa(activity="Customer accounts", *, status="approved", version=1, source="crm", **payload):
    base = {
        "purpose": "Providing and managing the customer's account",
        "personal_data_categories": ["Contact details"],
        "data_elements": ["public.customers.email", "public.customers.name"],
        "retention": "3 years after the account closes",
        "processors": [{
            "name": "MailCo", "role": "processor", "purpose": "sending account emails",
            "data_shared": ["email"], "location": "India",
        }],
        "recipients": ["MailCo"],
    }
    base.update(payload)
    return SimpleNamespace(
        id=uuid.uuid4(), org_id=ORG, source_name=source, processing_activity=activity,
        status=status, version=version, payload=base, edited_payload=None,
    )


def ev(table="customers", source="crm"):
    return SimpleNamespace(source_name=source, table_name=table)


# ── Matching (pure) ──────────────────────────────────────────────────────────────

def test_a_found_table_is_matched_to_the_activity_that_covers_it():
    ctx = pcs.build_context([ev("customers")], [ropa()])
    [activity] = ctx["activities"]
    assert activity["tables"] == ["customers"]
    assert activity["purpose"].startswith("Providing")
    assert activity["processors"][0]["name"] == "MailCo"
    assert ctx["undocumented"] == []


def test_a_table_no_approved_record_covers_is_reported_undocumented():
    ctx = pcs.build_context([ev("customers"), ev("orders")], [ropa()])
    assert ctx["undocumented"] == [("crm", "orders")]


def test_another_sources_activity_does_not_explain_this_source():
    ctx = pcs.build_context([ev("customers", source="crm")], [ropa(source="billing")])
    assert ctx["activities"] == [] and ctx["undocumented"] == [("crm", "customers")]


def test_the_newest_approved_version_is_used():
    old = ropa(version=1, purpose="Old purpose")
    new = ropa(version=2, purpose="New purpose")
    [activity] = pcs.build_context([ev()], [old, new])["activities"]
    assert activity["purpose"] == "New purpose" and activity["ropa_version"] == 2


def test_unknown_values_are_not_stated_as_facts():
    [activity] = pcs.build_context(
        [ev()], [ropa(purpose="Unknown", retention="Unknown", processors=[{"name": "Unknown"}], recipients=[])],
    )["activities"]
    assert activity["purpose"] is None and activity["retention"] is None
    assert activity["processors"] == []
    lines = "\n".join(pcs.letter_lines({"activities": [activity], "undocumented": []}))
    assert "Purpose: not recorded" in lines
    assert "Unknown" not in lines


def test_the_letter_section_names_every_recipient_and_what_was_shared():
    ctx = pcs.build_context([ev()], [ropa(recipients=["MailCo", "Tax Authority"])])
    text = "\n".join(pcs.letter_lines(ctx))
    assert "How we use this data, and who we share it with:" in text
    assert "MailCo (processor, for sending account emails, data shared: email, located in India)" in text
    assert "Tax Authority" in text
    assert "How long we keep it: 3 years" in text


# ── In the letter ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_access_letter_carries_the_processing_section(world, monkeypatch):
    _use_connector(monkeypatch, FakeConnector(matches=[match("customers")]))
    world.ropa_records.append(ropa())
    request = await _open_case("Show me my personal data.")
    await _verify(request)
    await _search(request)

    drafted = await dsr_routes.generate_response(request_id=request.id, user=ADMIN, db=FakeDB())
    assert "Purpose: Providing and managing the customer's account" in drafted["body_text"]
    assert "MailCo" in drafted["body_text"]
    processing = [f for f in drafted["grounded_facts"] if f["type"] == "processing"]
    assert processing and processing[0]["recipients"] == ["MailCo"]


@pytest.mark.asyncio
async def test_a_draft_ropa_record_is_never_told_to_the_requester(world, monkeypatch):
    _use_connector(monkeypatch, FakeConnector(matches=[match("customers")]))
    world.ropa_records.append(ropa(status="draft", purpose="A guess"))
    request = await _open_case("Show me my personal data.")
    await _verify(request)
    await _search(request)

    drafted = await dsr_routes.generate_response(request_id=request.id, user=ADMIN, db=FakeDB())
    assert "A guess" not in drafted["body_text"]
    assert "did not yet describe how it is used" in drafted["body_text"]
    assert any(f["type"] == "processing_undocumented" for f in drafted["grounded_facts"])


@pytest.mark.asyncio
async def test_a_deletion_letter_does_not_carry_the_section(world, monkeypatch):
    _use_connector(monkeypatch, FakeConnector(matches=[match("customers")]))
    world.ropa_records.append(ropa())
    request = await _open_case("Delete my personal information.")
    await _verify(request)
    await _search(request)

    drafted = await dsr_routes.generate_response(request_id=request.id, user=ADMIN, db=FakeDB())
    assert "How we use this data" not in drafted["body_text"]


@pytest.mark.asyncio
async def test_a_reviewer_can_see_the_context_before_drafting(world, monkeypatch):
    _use_connector(monkeypatch, FakeConnector(matches=[match("customers"), match("orders", 9)]))
    world.ropa_records.append(ropa())
    request = await _open_case("Show me my personal data.")
    await _verify(request)
    await _search(request)

    out = await dsr_routes.get_processing_context(request_id=request.id, user=ADMIN, db=FakeDB())
    assert [a["processing_activity"] for a in out["activities"]] == ["Customer accounts"]
    assert out["undocumented"] == [{"source": "crm", "table": "orders"}]

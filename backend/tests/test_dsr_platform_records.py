"""Processing records from the Consiva platform (2026-11-30): stored as approved ROPA records,
so an access letter's "how we use this data" section reads them unchanged."""

import uuid
from types import SimpleNamespace

import pytest

from app.agents.dsr.services import platform_records_service as svc
from app.agents.dsr.services import processing_context_service as ctx
from app.db.models import RopaDiscoveryRun, RopaRecordRow

ORG = uuid.uuid4()
ACCOUNT = svc.PlatformActivity(
    processing_activity="Account management",
    purpose="Account management",
    data_elements=["users.email", "users.full_name", "orders.user_id"],
    personal_data_categories=["Email", "Name"],
    retention="Delete 3 years after the account closes",
)


def test_platform_records_feed_the_access_letter():
    row = SimpleNamespace(
        id=uuid.uuid4(), source_name="salesflow", processing_activity="Account management",
        version=1, payload=svc._payload(ACCOUNT), edited_payload=None,
    )
    evidence = [SimpleNamespace(source_name="salesflow", table_name="users"),
                SimpleNamespace(source_name="salesflow", table_name="audit_events")]
    c = ctx.build_context(evidence, [row])
    (a,) = c["activities"]
    assert a["tables"] == ["users"] and a["purpose"] == "Account management"
    assert a["retention"] == "Delete 3 years after the account closes"
    assert c["undocumented"] == [("salesflow", "audit_events")]  # nothing confirmed: not guessed
    text = "\n".join(ctx.letter_lines(c))
    assert "Purpose: Account management" in text and "Email, Name" in text


class FakeDB:
    def __init__(self, rows=()):
        self.rows, self.added = list(rows), []

    async def execute(self, _stmt):
        rows = [r for r in self.rows if r.status == "approved"]
        return SimpleNamespace(scalars=lambda: iter(rows))

    def add(self, obj):
        if isinstance(obj, RopaDiscoveryRun):
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        return None


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch):
    async def record(db, **kw):
        db.audited = kw
    monkeypatch.setattr(svc.audit_service, "record", record)


@pytest.mark.asyncio
async def test_sync_adds_versions_only_when_something_changed():
    body = svc.PlatformRecords(source_name="salesflow", activities=[ACCOUNT])
    db = FakeDB()
    assert await svc.sync(db, ORG, body, actor_user_id=None) == {"added": 1, "unchanged": 0, "retired": 0}
    first = next(o for o in db.added if isinstance(o, RopaRecordRow))
    assert first.status == "approved" and first.version == 1 and not first.review_required
    assert first.payload["origin"] == svc.ORIGIN

    again = FakeDB([first])
    assert await svc.sync(again, ORG, body, actor_user_id=None) == {"added": 0, "unchanged": 1, "retired": 0}
    assert again.added == []  # identical: no new version, no run

    changed = svc.PlatformRecords(source_name="salesflow", activities=[
        ACCOUNT.model_copy(update={"retention": "Delete 2 years after the account closes"})])
    db3 = FakeDB([first])
    assert await svc.sync(db3, ORG, changed, actor_user_id=None) == {"added": 1, "unchanged": 0, "retired": 0}
    new = next(o for o in db3.added if isinstance(o, RopaRecordRow))
    assert new.version == 2 and new.supersedes_id == first.id and first.status == "superseded"


def test_a_proposed_purpose_is_shown_and_marked_in_the_letter():
    lead = svc.PlatformActivity(
        processing_activity="Direct marketing (proposed)", purpose="Direct marketing",
        purpose_status="proposed", data_elements=["tbl_lead.email"],
    )
    row = SimpleNamespace(
        id=uuid.uuid4(), source_name="Swaransoft", processing_activity=lead.processing_activity,
        version=1, payload=svc._payload(lead), edited_payload=None,
    )
    c = ctx.build_context([SimpleNamespace(source_name="Swaransoft", table_name="tbl_Lead")], [row])
    (a,) = c["activities"]
    assert a["purpose_status"] == "proposed" and c["undocumented"] == []
    text = "\n".join(ctx.letter_lines(c))
    assert "Purpose: Direct marketing (our assessment; not yet confirmed by our review)" in text
    assert ctx.facts(c)[0]["purpose_status"] == "proposed"


@pytest.mark.asyncio
async def test_a_record_no_longer_sent_is_retired():
    proposed = svc.PlatformActivity(
        processing_activity="Account management (proposed)", purpose="Account management",
        purpose_status="proposed", data_elements=["users.email"],
    )
    db = FakeDB()
    await svc.sync(db, ORG, svc.PlatformRecords(source_name="s", activities=[proposed]), actor_user_id=None)
    old = next(o for o in db.added if isinstance(o, RopaRecordRow))
    db2 = FakeDB([old])  # now confirmed: the proposed record is not sent any more
    out = await svc.sync(db2, ORG, svc.PlatformRecords(source_name="s", activities=[ACCOUNT]), actor_user_id=None)
    assert out == {"added": 1, "unchanged": 0, "retired": 1} and old.status == "superseded"
    foreign = SimpleNamespace(processing_activity="HR", status="approved", payload={"origin": "ropa"},
                              content_hash="x", version=1, id=uuid.uuid4())
    db3 = FakeDB([foreign])
    await svc.sync(db3, ORG, svc.PlatformRecords(source_name="s", activities=[]), actor_user_id=None)
    assert foreign.status == "approved"  # another origin's record is never touched

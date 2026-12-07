"""Breach Detection agent: pure-logic tests. No database, no network, no LLM."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.agents.breach.detection import inventory, rules, scoring
from app.agents.breach.detection.normalise import NormalisedEvent, from_google_workspace, from_m365

T0 = datetime(2026, 12, 4, 17, 3, tzinfo=UTC)
KYC = ["Government Identifier / High-Risk", "Identity Data"]


def ev(**kw) -> NormalisedEvent:
    base = {"event_id": "e1", "source_kind": "postgres", "occurred_at": T0,
            "actor": {"id": "rahul@client.com", "type": "human", "ip": "103.1.1.1", "geo": "IN"},
            "action": "read", "object": {"kind": "table", "ref": "public.customers"}}
    base.update(kw)
    return NormalisedEvent(**base)


def ids(hits):
    return {h.rule.rule_id for h in hits}


# ── Normalisation ────────────────────────────────────────────────────────────────

def test_raw_sql_is_refused():
    with pytest.raises(ValidationError):
        ev(flags={"query": "select * from customers"})


def test_unknown_action_is_refused():
    with pytest.raises(ValidationError):
        ev(action="teleport")


def test_naive_time_becomes_utc():
    assert ev(occurred_at=datetime(2026, 12, 4, 10, 0)).occurred_at.tzinfo is not None


def test_google_workspace_public_link_becomes_external_share():
    item = {"id": {"time": "2026-12-04T10:00:00Z", "uniqueQualifier": "q1"},
            "actor": {"email": "a@client.com"}, "ipAddress": "1.2.3.4",
            "events": [{"name": "change_document_visibility",
                        "parameters": [{"name": "doc_id", "value": "DOC1"},
                                       {"name": "visibility", "value": "people_with_link"}]}]}
    out = from_google_workspace(item)
    assert len(out) == 1 and out[0].action == "share_external"
    assert out[0].flags["share_scope"] == "anyone" and out[0].object.ref == "DOC1"


def test_m365_download_and_irrelevant_record():
    rec = {"Id": "x1", "Operation": "FileDownloaded", "CreationTime": "2026-12-04T10:00:00",
           "UserId": "b@client.com", "ClientIP": "5.6.7.8", "ObjectId": "https://sp/file.xlsx"}
    out = from_m365(rec)
    assert out.action == "download" and out.object.kind == "file"
    assert from_m365({"Id": "x2", "Operation": "MailItemsAccessed", "CreationTime": "2026-12-04T10:00:00"}) is None


# ── Inventory ────────────────────────────────────────────────────────────────────

def test_inventory_from_ropa_snapshot_matches_schema_qualified_names():
    snap = {"columns": {"customers.pan_number": "text", "customers.email": "text", "logs.msg": "text"},
            "classifications": {"customers.pan_number": "Government Identifier / High-Risk",
                                "customers.email": "Contact Data"}}
    inv = inventory.PiiInventory.from_snapshots([snap])
    cats = inv.categories_for("table", "public.Customers")
    assert "Government Identifier / High-Risk" in cats and "Contact Data" in cats
    assert inventory.sensitivity(cats) == 1.0
    assert inventory.sensitivity([]) == inventory.NON_PII_SENSITIVITY


def test_bad_snapshot_does_not_raise():
    assert inventory.PiiInventory.from_snapshots([{"columns": "nonsense"}]).tables == {}


# ── Rules ────────────────────────────────────────────────────────────────────────

def test_export_on_pii_table_fires_and_not_on_non_pii():
    e = ev(action="export", flags={"export_command": True})
    assert "R01" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=KYC)))
    assert "R01" not in ids(rules.evaluate(e, rules.RuleContext(pii_categories=[])))


def test_select_no_where_only_for_humans():
    e = ev(flags={"no_where": True})
    assert "R02" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=KYC)))
    svc = ev(flags={"no_where": True}, actor={"id": "etl", "type": "service"})
    assert "R02" not in ids(rules.evaluate(svc, rules.RuleContext(pii_categories=KYC)))


def test_schema_enum_ignores_admins():
    e = ev(action="schema_read")
    assert "R04" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=[])))
    ctx = rules.RuleContext(pii_categories=[], admin_users=frozenset({"rahul@client.com"}))
    assert "R04" not in ids(rules.evaluate(e, ctx))


def test_grant_suppressed_inside_change_window():
    e = ev(action="permission_change")
    assert "R05" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=KYC)))
    assert "R05" not in ids(rules.evaluate(e, rules.RuleContext(pii_categories=KYC, in_maintenance=True)))


def test_mass_delete_threshold():
    small = ev(action="delete", volume={"rows": 10})
    big = ev(action="delete", volume={"rows": 50_000})
    assert "R06" not in ids(rules.evaluate(small, rules.RuleContext(pii_categories=KYC)))
    assert "R06" in ids(rules.evaluate(big, rules.RuleContext(pii_categories=KYC)))


def test_new_login_origin_learns_first_then_alerts():
    e = ev(action="login", object={"kind": "account", "ref": "rahul@client.com"})
    assert "R07" not in ids(rules.evaluate(e, rules.RuleContext(pii_categories=[])))  # never seen: learn
    known = rules.RuleContext(pii_categories=[], known_ips={"10.0.0.1"}, known_geos={"IN"})
    assert "R07" in ids(rules.evaluate(e, known))
    trusted = rules.RuleContext(pii_categories=[], known_ips={"10.0.0.1"}, known_geos={"IN"},
                                trusted_ip_prefixes=("103.",))
    assert "R07" not in ids(rules.evaluate(e, trusted))


def test_file_share_and_bulk_download():
    share = ev(source_kind="gdrive", action="share_external", object={"kind": "file", "ref": "DOC"},
               flags={"share_scope": "anyone"})
    assert "R08" in ids(rules.evaluate(share, rules.RuleContext(pii_categories=["Health Data"])))
    dl = ev(source_kind="m365", action="download", object={"kind": "file", "ref": "x"}, volume={"files": 80})
    assert "R09" in ids(rules.evaluate(dl, rules.RuleContext(pii_categories=["Health Data"])))


def test_canary_fires_critical_on_actor_or_object():
    e = ev(actor={"id": "canary_dbuser", "type": "unknown"}, action="login")
    hits = rules.evaluate(e, rules.RuleContext(pii_categories=[], canary_identifiers=frozenset({"canary_dbuser"})))
    assert any(h.rule.rule_id == "R10" and h.severity == "critical" for h in hits)


def test_disabled_rule_and_severity_override():
    e = ev(action="export", flags={"export_command": True})
    ctx = rules.RuleContext(pii_categories=KYC)
    assert "R01" not in ids(rules.evaluate(e, ctx, disabled=frozenset({"R01"})))
    hits = rules.evaluate(e, ctx, overrides={"R01": "critical"})
    assert next(h for h in hits if h.rule.rule_id == "R01").severity == "critical"


def test_suppression_for_service_account_and_job_but_reason_given():
    e = ev(actor={"id": "backup_svc", "type": "service"}, action="export")
    ctx = rules.RuleContext(pii_categories=KYC, service_accounts={"backup_svc": {"export"}})
    assert rules.suppression_reason(e, ctx, []) is not None
    ctx2 = rules.RuleContext(pii_categories=KYC)
    job = [{"actor": "backup_svc", "action": "export"}]
    assert rules.suppression_reason(e, ctx2, job) is not None
    assert rules.suppression_reason(ev(), ctx2, job) is None


def test_maintenance_window_formats():
    assert rules.in_window(T0, [{"start": "2026-12-04T17:00:00Z", "end": "2026-12-04T18:00:00Z"}])
    assert rules.in_window(T0, [{"weekday": T0.weekday(), "from_hour": 17, "to_hour": 18}])
    assert not rules.in_window(T0, [{"weekday": (T0.weekday() + 1) % 7}])


# ── Scoring ──────────────────────────────────────────────────────────────────────

def test_kyc_bulk_read_scores_far_above_contact_bulk_read():
    kyc = scoring.signal_score(scoring.STRENGTH["high"], 1.0, 200_000)
    contact = scoring.signal_score(scoring.STRENGTH["high"], 0.4, 200_000)
    assert kyc >= 70 and contact < 45 and kyc > 2 * contact


def test_chain_scores_higher_than_single_step():
    single = scoring.incident_score([40.0], {"collection"})
    chain = scoring.incident_score([40.0, 20.0, 30.0], {"access", "discovery", "collection", "exfiltration"})
    assert chain > single and chain <= 100


def test_canary_forces_critical():
    assert scoring.incident_severity(5.0, has_canary=True) == "critical"
    assert scoring.incident_severity(5.0, has_canary=False) == "low"


def test_zscore_needs_history_and_flags_spike():
    assert scoring.zscore([1.0] * 10, 100.0) is None
    hist = [10.0] * 300 + [12.0] * 36
    assert scoring.zscore(hist, 500.0) > 3
    assert scoring.zscore(hist, 11.0) < 3


def test_volume_factor_bounds():
    assert scoring.volume_factor(None) == 1.0
    assert scoring.volume_factor(10**9) == 3.0


def test_summary_always_says_suspected():
    from app.agents.breach.detection.models import BdIncident, BdSignal
    from app.agents.breach.detection.service import summarise
    inc = BdIncident(actor_id="rahul@client.com", severity="high", score=60.0, stages=["collection"],
                     pii_categories=KYC, estimated_people=200000, first_event_at=T0,
                     last_event_at=T0 + timedelta(minutes=5))
    sig = BdSignal(rule_id="R11", detector="rule", reason="a person read 200000 rows", occurred_at=T0)
    text = summarise(inc, [sig])
    assert text.startswith("SUSPECTED") and "Nothing has been confirmed" in text


# ── Fixes from the live test of 7 Dec 2026 ───────────────────────────────────────

def test_whole_table_export_without_row_count_is_not_medium():
    """A COPY of the Aadhaar table with no pg_stat_statements count used to score 25 (medium)."""
    assert scoring.is_whole_table("export", {}) and scoring.is_whole_table("read", {"no_where": True})
    assert not scoring.is_whole_table("read", {})
    # listing information_schema (R04) has no WHERE but is not a personal-data table
    assert not scoring.is_whole_table("read", {"no_where": True, "schema_enum": True}, on_pii=False)
    before = scoring.signal_score(scoring.STRENGTH["high"], 1.0, None)
    after = scoring.signal_score(scoring.STRENGTH["high"], 1.0, None, whole_table=True)
    assert scoring.band(before) == "medium" and scoring.band(after) == "high"
    # a known row count still decides when there is one
    assert scoring.signal_score(scoring.STRENGTH["high"], 1.0, 1, whole_table=True) == before


def test_alert_title_keeps_acronyms():
    assert scoring.alert_title("Bulk read of a PII table by a person") == "bulk read of a PII table by a person"
    assert scoring.alert_title("SELECT with no WHERE on a PII table") == "SELECT with no WHERE on a PII table"
    assert scoring.alert_title("DROP or TRUNCATE on a PII table").startswith("DROP")


def test_summary_uses_client_local_time_with_label():
    from app.agents.breach.detection.models import BdIncident, BdSignal
    from app.agents.breach.detection.service import summarise
    inc = BdIncident(actor_id="rahul", severity="high", score=60.0, stages=[], pii_categories=[],
                     first_event_at=T0, last_event_at=T0 + timedelta(minutes=5))
    sig = BdSignal(rule_id="R11", detector="rule", reason="x", occurred_at=T0)
    text = summarise(inc, [sig], utc_offset_minutes=330)     # T0 = 17:03 UTC = 22:33 IST
    assert "22:33 and 22:38 IST" in text and "- 22:33 [R11]" in text
    assert scoring.tz_label(0) == "UTC" and scoring.tz_label(-300) == "UTC-05:00"


def test_repeats_fold_into_one_signal():
    from app.agents.breach.detection.models import BdSignal
    from app.agents.breach.detection.service import _last_seen, _merge_repeat
    sig = BdSignal(rule_id="R02", detector="rule", reason="no WHERE on public.kyc", score=33.0,
                   occurred_at=T0, inputs={"people_estimate": None})
    _merge_repeat(sig, 30.0, None, T0 + timedelta(minutes=1))
    _merge_repeat(sig, 50.0, 20_000, T0 + timedelta(minutes=3))
    assert sig.reason == "no WHERE on public.kyc (seen 3 times)"
    assert sig.score == 50.0 and sig.inputs["people_estimate"] == 20_000
    assert _last_seen(sig) == T0 + timedelta(minutes=3)


# ── R12-R20, snapshot monitor, business hours, readiness ─────────────────────────

def test_twenty_rules_each_with_attack_id():
    assert len(rules.RULES) == 20 and len(rules.RULES_BY_ID) == 20
    assert all(r.attack.startswith("T") for r in rules.RULES)


def test_failed_login_burst():
    e = ev(action="login_failed", object={"kind": "account", "ref": "admin"})
    assert "R12" not in ids(rules.evaluate(e, rules.RuleContext(pii_categories=[], failed_logins_10min=4)))
    assert "R12" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=[], failed_logins_10min=5)))


def test_off_hours_bulk_and_service_off_script():
    e = ev(volume={"rows": 5000})
    assert "R13" in ids(rules.evaluate(e, rules.RuleContext(pii_categories=KYC, outside_business_hours=True)))
    svc = ev(actor={"id": "etl", "type": "service"}, action="export")
    ctx = rules.RuleContext(pii_categories=KYC, service_accounts={"etl": {"read"}})
    assert "R14" in ids(rules.evaluate(svc, ctx))


def test_large_transfer_drop_audit_tamper_first_touch_mass_share_untrusted():
    assert "R15" in ids(rules.evaluate(ev(action="export", volume={"bytes": 200_000_000}), rules.RuleContext(pii_categories=KYC)))
    assert "R16" in ids(rules.evaluate(ev(action="delete", flags={"drop_table": True}), rules.RuleContext(pii_categories=KYC)))
    assert "R17" in ids(rules.evaluate(ev(action="permission_change", flags={"audit_disabled": True}), rules.RuleContext(pii_categories=[])))
    assert "R18" in ids(rules.evaluate(ev(volume={"rows": 5000}), rules.RuleContext(pii_categories=KYC, first_touch=True)))
    share = ev(source_kind="gdrive", action="share_external", object={"kind": "file", "ref": "d"}, volume={"files": 20})
    assert "R19" in ids(rules.evaluate(share, rules.RuleContext(pii_categories=[])))
    assert "R20" in ids(rules.evaluate(ev(), rules.RuleContext(pii_categories=KYC, trusted_ip_prefixes=("10.",))))
    assert "R20" not in ids(rules.evaluate(ev(), rules.RuleContext(pii_categories=KYC, trusted_ip_prefixes=("103.",))))


def test_outside_hours_uses_local_time_and_weekends():
    from app.agents.breach.detection.service import outside_hours
    # 2026-12-04 is a Friday. 05:00 UTC = 10:30 IST -> inside; 17:00 UTC = 22:30 IST -> outside.
    assert not outside_hours(datetime(2026, 12, 4, 5, 0, tzinfo=UTC), {"from_hour": 9, "to_hour": 19})
    assert outside_hours(datetime(2026, 12, 4, 17, 0, tzinfo=UTC), {"from_hour": 9, "to_hour": 19})
    assert outside_hours(datetime(2026, 12, 5, 5, 0, tzinfo=UTC), {})          # Saturday


def test_snapshot_diff_finds_drop_row_loss_schema_and_encryption():
    from app.agents.breach.detection.operations import diff_snapshots
    prev = {"a": {"row_count": 1000, "columns_hash": "x"}, "b": {"row_count": 500},
            "c": {"row_count": 10, "high_entropy_ratio": 0.0}}
    cur = {"a": {"row_count": 700, "columns_hash": "y"}, "c": {"row_count": 10, "high_entropy_ratio": 0.9}}
    found = {(r, t) for r, _s, t, _m in diff_snapshots(prev, cur)}
    assert {("S01", "b"), ("S02", "a"), ("S03", "a"), ("S04", "c")} <= found
    assert diff_snapshots(cur, cur) == []


def test_readiness_gives_fix_steps_unless_on():
    from types import SimpleNamespace
    from app.agents.breach.detection.operations import readiness
    off = SimpleNamespace(id="1", name="db", audit_status="off", audit_note=None, source_kind="postgres")
    on = SimpleNamespace(id="1", name="db", audit_status="on", audit_note=None, source_kind="postgres")
    assert readiness(off)["fix_steps"] and readiness(off)["snapshot_only"]
    assert readiness(on)["fix_steps"] == []


def test_llm_summary_off_by_default(monkeypatch):
    from app.agents.breach.detection.operations import llm_summary_enabled
    monkeypatch.delenv("BREACH_DETECTION_LLM_SUMMARY", raising=False)
    assert llm_summary_enabled() is False

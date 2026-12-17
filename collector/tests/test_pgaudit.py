"""Collector parsing tests: sample csvlog lines in, normalised events out. No I/O."""

from consiva_collector import pgaudit
from consiva_collector.main import minute_aggregates


def line(user, msg, when="2026-12-04 17:03:11.123 UTC", conn="103.1.1.1:5544"):
    import csv, io
    row = [when, user, "app", "123", conn, "s1", "1", "SELECT", when, "3/1", "0", "LOG", "00000", msg]
    buf = io.StringIO(); csv.writer(buf).writerow(row); return buf.getvalue()


def test_select_without_where_is_a_read_with_flag_and_no_sql():
    ev = pgaudit.parse_lines(line("rahul", 'AUDIT: SESSION,1,1,READ,SELECT,TABLE,public.customers,"select * from customers",<none>'), "f")[0]
    assert ev["action"] == "read" and ev["flags"]["no_where"] and ev["object"]["ref"] == "public.customers"
    assert "select" not in str(ev).lower().replace("schema", "")  # SQL text never leaves


def test_copy_to_is_export():
    ev = pgaudit.parse_lines(line("rahul", "AUDIT: SESSION,1,1,READ,COPY,TABLE,public.kyc,\"copy kyc to '/tmp/x.csv'\",<none>"), "f")[0]
    assert ev["action"] == "export" and ev["flags"]["export_command"]


def test_paginated_read_and_shape_ignores_literals():
    a = pgaudit.sql_flags("select * from customers limit 1000 offset 5000")
    assert a.get("paginated_full_read")
    assert pgaudit.query_shape("select * from t where id = 5") == pgaudit.query_shape("select * from t where id = 9")


def test_grant_drop_truncate_and_audit_off():
    assert pgaudit.sql_flags("GRANT SELECT ON customers TO bob")["grant_or_role"]
    assert pgaudit.sql_flags("drop table customers")["drop_table"]
    assert pgaudit.sql_flags("truncate customers")["truncate"]
    assert pgaudit.sql_flags("alter system set pgaudit.log = 'none'")["audit_disabled"]


def test_logins_and_failed_logins():
    ok = pgaudit.parse_lines(line("rahul", "connection authorized: user=rahul database=app"), "f")[0]
    bad = pgaudit.parse_lines(line("", 'password authentication failed for user "admin"'), "f")[0]
    assert ok["action"] == "login" and ok["actor"]["ip"] == "103.1.1.1"
    assert bad["action"] == "login_failed" and bad["actor"]["id"] == "admin"


def test_irrelevant_lines_ignored_and_service_accounts_marked():
    assert pgaudit.parse_lines(line("x", "checkpoint complete"), "f") == []
    ev = pgaudit.parse_lines(line("etl", 'AUDIT: SESSION,1,1,READ,SELECT,TABLE,public.a,"select 1 from a where x=1",<none>'),
                             "f", 0, frozenset({"etl"}))[0]
    assert ev["actor"]["type"] == "service"


def test_minute_aggregates_group_by_actor_object_minute():
    evs = pgaudit.parse_lines(line("r", 'AUDIT: SESSION,1,1,READ,SELECT,TABLE,public.a,"select * from a",<none>') * 3, "f")
    aggs = minute_aggregates(evs)
    assert len(aggs) == 1 and aggs[0]["events"] == 3

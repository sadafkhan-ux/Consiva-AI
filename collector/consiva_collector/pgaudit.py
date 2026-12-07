"""Turn Postgres csvlog lines (with pgaudit) into Consiva's normalised events.

Runs INSIDE the client network. The SQL text is read here to work out flags and a query
fingerprint, and then dropped: only the event, the flags and the fingerprint leave.
Pure functions, no I/O, so they can be tested on sample lines.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import UTC, datetime

# Postgres csvlog column positions (stable since PG 9.0; extra trailing columns ignored).
COL_TIME, COL_USER, COL_DB, COL_FROM, COL_MESSAGE = 0, 1, 2, 4, 13

_SYSTEM_SCHEMAS = ("information_schema.", "pg_catalog.")
_LITERALS = re.compile(r"'(?:[^']|'')*'|\b\d+(?:\.\d+)?\b")
_SPACES = re.compile(r"\s+")


def query_shape(sql: str) -> str:
    """Fingerprint with every literal removed: same query, different values -> same shape."""
    norm = _SPACES.sub(" ", _LITERALS.sub("?", sql or "")).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def sql_flags(sql: str) -> dict:
    s = _SPACES.sub(" ", (sql or "")).lower()
    flags: dict = {}
    if re.search(r"\bcopy\b.*\bto\b", s) or "into outfile" in s:
        flags["export_command"] = True
    if s.startswith("select") and " where " not in s and " from " in s:
        flags["no_where"] = True
    m = re.search(r"\boffset\s+(\d+)", s)
    if m and " limit " in s and int(m.group(1)) > 0 and " where " not in s.split(" limit ")[0]:
        flags["paginated_full_read"] = True
    if re.search(r"\b(grant|create role|create user|alter role|alter user)\b", s):
        flags["grant_or_role"] = True
    if re.search(r"\bdrop table\b", s):
        flags["drop_table"] = True
    if re.search(r"\btruncate\b", s):
        flags["truncate"] = True
    if re.search(r"pgaudit\.log\s*(=|to)\s*'?none", s) or re.search(r"drop extension\s+(if exists\s+)?pgaudit", s):
        flags["audit_disabled"] = True
    if any(x in s for x in ("information_schema", "pg_catalog.pg_tables", "pg_class")):
        flags["schema_enum"] = True
    return flags


def _action(audit_class: str, command: str, flags: dict) -> str:
    c, cmd = audit_class.upper(), command.upper()
    if flags.get("audit_disabled"):
        return "permission_change"
    if flags.get("export_command") or cmd == "COPY":
        return "export"
    if flags.get("drop_table") or flags.get("truncate") or cmd in ("DELETE", "TRUNCATE TABLE", "DROP TABLE"):
        return "delete"
    if c == "ROLE" or flags.get("grant_or_role"):
        return "permission_change"
    if c == "WRITE" or cmd in ("INSERT", "UPDATE"):
        return "write"
    if flags.get("schema_enum"):
        return "schema_read"
    return "read"


def _when(value: str) -> datetime:
    # csvlog: '2026-12-04 17:03:11.123 IST' -- the zone name is dropped, treat as UTC unless
    # the server logs in UTC (recommended: log_timezone = 'UTC').
    text = value.rsplit(" ", 1)[0] if value.count(" ") >= 2 else value
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt = datetime.now(UTC)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _ip(conn_from: str) -> str | None:
    host = (conn_from or "").split(":")[0].strip()
    return host or None


def parse_audit_message(message: str) -> dict | None:
    """'AUDIT: SESSION,1,1,READ,SELECT,TABLE,public.customers,select ...,<none>'"""
    if not message.startswith("AUDIT: "):
        return None
    parts = next(csv.reader(io.StringIO(message[len("AUDIT: "):])), [])
    if len(parts) < 8:
        return None
    return {"class": parts[3], "command": parts[4], "object_type": parts[5],
            "object_name": parts[6], "statement": parts[7]}


def to_event(row: list[str], ref: str, service_accounts: frozenset[str] = frozenset()) -> dict | None:
    """One csvlog row -> one normalised event dict, or None if not relevant."""
    if len(row) <= COL_MESSAGE:
        return None
    msg, user = row[COL_MESSAGE], row[COL_USER] or None
    when, ip = _when(row[COL_TIME]), _ip(row[COL_FROM])
    actor = {"id": user, "type": "service" if user and user.lower() in service_accounts else
             ("human" if user else "unknown"), "ip": ip}
    eid = hashlib.sha256(f"{ref}|{row[COL_TIME]}|{msg}".encode()).hexdigest()[:32]

    if msg.startswith("connection authorized:"):
        return {"event_id": eid, "source_kind": "postgres", "occurred_at": when.isoformat(),
                "actor": actor, "action": "login", "object": {"kind": "account", "ref": user}, "raw_ref": ref}
    m = re.match(r'password authentication failed for user "([^"]+)"', msg)
    if m:
        actor["id"] = m.group(1)
        return {"event_id": eid, "source_kind": "postgres", "occurred_at": when.isoformat(),
                "actor": actor, "action": "login_failed", "object": {"kind": "account", "ref": m.group(1)},
                "raw_ref": ref}

    audit = parse_audit_message(msg)
    if not audit:
        return None
    flags = sql_flags(audit["statement"])
    name = audit["object_name"] or ""
    if name.startswith(_SYSTEM_SCHEMAS):
        flags["schema_enum"] = True
    return {"event_id": eid, "source_kind": "postgres", "occurred_at": when.isoformat(), "actor": actor,
            "action": _action(audit["class"], audit["command"], flags),
            "object": {"kind": "table", "ref": name or None},
            "query_shape": query_shape(audit["statement"]), "flags": flags, "raw_ref": ref}


def parse_lines(text: str, file_label: str, start_line: int = 0,
                service_accounts: frozenset[str] = frozenset()) -> list[dict]:
    events = []
    for i, row in enumerate(csv.reader(io.StringIO(text)), start=start_line):
        ev = to_event(row, f"{file_label}:{i}", service_accounts)
        if ev:
            events.append(ev)
    return events

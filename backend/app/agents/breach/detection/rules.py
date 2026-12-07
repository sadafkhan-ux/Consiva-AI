"""Day-1 detection rules. Deterministic: no model decides anything here.

Each rule reads one normalised event plus the tenant context and returns a reason
string when it fires. Every rule except the login and canary rules only fires on an
object that holds personal data -- a bulk read of a logs table is not a breach signal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from app.agents.breach.detection import vocab
from app.agents.breach.detection.normalise import NormalisedEvent


@dataclass
class RuleContext:
    pii_categories: list[str]                   # categories on this event's object
    admin_users: frozenset[str] = frozenset()
    service_accounts: dict[str, set[str]] = field(default_factory=dict)  # id -> allowed actions
    bulk_row_threshold: int = 10_000
    bulk_file_threshold: int = 50
    in_maintenance: bool = False
    # Login profile for the actor: None = never seen before (first login is learning,
    # not an alert).
    known_ips: set[str] | None = None
    known_geos: set[str] | None = None
    trusted_ip_prefixes: tuple[str, ...] = ()
    canary_identifiers: frozenset[str] = frozenset()
    failed_logins_10min: int = 0          # including this one
    outside_business_hours: bool = False
    first_touch: bool = False             # this actor has never touched this object before


@dataclass(frozen=True)
class Rule:
    rule_id: str
    title: str
    severity: str
    attack: str            # MITRE ATT&CK technique
    stage: str
    sources: str           # 'db' | 'files' | 'any'
    check: Callable[[NormalisedEvent, RuleContext], str | None]


@dataclass(frozen=True)
class RuleHit:
    rule: Rule
    reason: str
    severity: str


def _is_db(ev: NormalisedEvent) -> bool:
    return ev.source_kind in vocab.DB_KINDS


def _is_human(ev: NormalisedEvent) -> bool:
    return ev.actor.type == "human"


def _actor(ev: NormalisedEvent) -> str:
    return (ev.actor.id or "").lower()


def _obj(ev: NormalisedEvent) -> str:
    return ev.object.ref or "an object"


# ── The rules ────────────────────────────────────────────────────────────────────

def _r01_export(ev, ctx):
    if _is_db(ev) and ctx.pii_categories and (ev.action == "export" or ev.flags.get("export_command")):
        return f"export command (COPY TO / bcp / INTO OUTFILE) on {_obj(ev)}, which holds personal data"
    return None


def _r02_select_no_where(ev, ctx):
    if (_is_db(ev) and ctx.pii_categories and _is_human(ev) and ev.action == "read"
            and ev.flags.get("no_where")):
        return f"a person ran SELECT with no WHERE clause on {_obj(ev)}"
    return None


def _r03_paginated(ev, ctx):
    if _is_db(ev) and ctx.pii_categories and ev.action == "read" and ev.flags.get("paginated_full_read"):
        return f"paginated full-table read (LIMIT/OFFSET loop) on {_obj(ev)}"
    return None


def _r04_schema_enum(ev, ctx):
    if (_is_db(ev) and (ev.action == "schema_read" or ev.flags.get("schema_enum"))
            and _actor(ev) and _actor(ev) not in ctx.admin_users and _actor(ev) not in ctx.service_accounts):
        return f"schema enumeration (information_schema / sys.tables) by non-admin {ev.actor.id}"
    return None


def _r05_grant(ev, ctx):
    if (_is_db(ev) and (ev.action == "permission_change" or ev.flags.get("grant_or_role"))
            and ctx.pii_categories and not ctx.in_maintenance):
        return f"new user, role or GRANT on {_obj(ev)} outside a change window"
    return None


def _r06_mass_write(ev, ctx):
    if (_is_db(ev) and ctx.pii_categories and ev.action in ("delete", "write")
            and (ev.flags.get("mass_write") or (ev.volume.rows or 0) >= ctx.bulk_row_threshold)):
        return f"mass {ev.action.upper()} of {ev.volume.rows or 'many'} rows on {_obj(ev)}"
    return None


def _r07_new_login_origin(ev, ctx):
    if ev.action != "login" or ctx.known_ips is None:
        return None
    ip, geo = ev.actor.ip, ev.actor.geo
    if ip and any(ip.startswith(p) for p in ctx.trusted_ip_prefixes):
        return None
    if geo and ctx.known_geos is not None and geo not in ctx.known_geos:
        return f"login by {ev.actor.id} from country {geo}, never seen for this user"
    if ip and ip not in ctx.known_ips:
        return f"login by {ev.actor.id} from IP {ip}, never seen for this user"
    return None


def _r08_external_share(ev, ctx):
    if ev.source_kind in vocab.FILE_KINDS and ctx.pii_categories and ev.action == "share_external":
        scope = ev.flags.get("share_scope") or "external"
        who = "anyone with the link" if scope == "anyone" else "an outside domain"
        return f"file {_obj(ev)} holding personal data shared with {who}"
    return None


def _r09_bulk_download(ev, ctx):
    if (ev.source_kind in vocab.FILE_KINDS and ctx.pii_categories and ev.action == "download"
            and (ev.volume.files or 0) >= ctx.bulk_file_threshold):
        return f"bulk download of {ev.volume.files} files holding personal data"
    return None


def _r10_canary(ev, ctx):
    hits = {x for x in (_actor(ev), (ev.object.ref or "").lower()) if x} & ctx.canary_identifiers
    if hits:
        return f"canary touched: {sorted(hits)[0]} -- a planted record or credential was used"
    return None


def _r11_bulk_read(ev, ctx):
    if (_is_db(ev) and ctx.pii_categories and _is_human(ev) and ev.action == "read"
            and (ev.volume.rows or 0) >= ctx.bulk_row_threshold):
        return f"a person read {ev.volume.rows} rows from {_obj(ev)}"
    return None


RULES: tuple[Rule, ...] = (
    Rule("R01", "Export command on a PII table", "high", "T1048", vocab.STAGE_EXFILTRATION, "db", _r01_export),
    Rule("R02", "SELECT with no WHERE on a PII table by a person", "medium", "T1213", vocab.STAGE_COLLECTION, "db", _r02_select_no_where),
    Rule("R03", "Paginated full-table read on a PII table", "high", "T1213", vocab.STAGE_COLLECTION, "db", _r03_paginated),
    Rule("R04", "Schema enumeration by a non-admin", "medium", "T1082", vocab.STAGE_DISCOVERY, "db", _r04_schema_enum),
    Rule("R05", "New user, role or GRANT on a PII table outside a change window", "high", "T1098", vocab.STAGE_PRIVILEGE, "db", _r05_grant),
    Rule("R06", "Mass DELETE or UPDATE on a PII table", "high", "T1485", vocab.STAGE_IMPACT, "db", _r06_mass_write),
    Rule("R07", "Login from an IP or country never seen for this user", "medium", "T1078", vocab.STAGE_ACCESS, "any", _r07_new_login_origin),
    Rule("R08", "File holding PII shared with anyone or an outside domain", "high", "T1567", vocab.STAGE_EXFILTRATION, "files", _r08_external_share),
    Rule("R09", "Bulk download of files holding PII", "high", "T1530", vocab.STAGE_COLLECTION, "files", _r09_bulk_download),
    Rule("R10", "Canary record or canary credential touched", "critical", "T1078", vocab.STAGE_ACCESS, "any", _r10_canary),
    Rule("R11", "Bulk read of a PII table by a person", "high", "T1213", vocab.STAGE_COLLECTION, "db", _r11_bulk_read),
)


# ── R12-R20: the rest of the plan's ~20 day-1 rules ──────────────────────────────

def _r12_failed_logins(ev, ctx):
    if ev.action == "login_failed" and ctx.failed_logins_10min >= FAILED_LOGIN_LIMIT:
        return (f"{ctx.failed_logins_10min} failed logins for {ev.actor.id or 'an account'} "
                "in 10 minutes")
    return None


def _r13_off_hours(ev, ctx):
    if (ctx.pii_categories and _is_human(ev) and ctx.outside_business_hours
            and ev.action in ("read", "export", "download", "delete")
            and (ev.volume.rows or ev.volume.files or 0) >= OFF_HOURS_MIN_VOLUME):
        return f"{ev.actor.id} used personal data in {_obj(ev)} outside business hours"
    return None


def _r14_service_off_script(ev, ctx):
    allowed = ctx.service_accounts.get(_actor(ev))
    if allowed and ctx.pii_categories and ev.action not in allowed and ev.action not in ("login",):
        return (f"service account {ev.actor.id} did {ev.action} on {_obj(ev)}; its declared "
                f"actions are {sorted(allowed)}")
    return None


def _r15_large_transfer(ev, ctx):
    if (ctx.pii_categories and ev.action in ("export", "download", "read")
            and (ev.volume.bytes or 0) >= LARGE_TRANSFER_BYTES):
        return f"{(ev.volume.bytes or 0) // 1_000_000} MB of personal data moved from {_obj(ev)}"
    return None


def _r16_drop_truncate(ev, ctx):
    if (_is_db(ev) and ctx.pii_categories and ev.action == "delete"
            and (ev.flags.get("drop_table") or ev.flags.get("truncate"))):
        what = "DROP TABLE" if ev.flags.get("drop_table") else "TRUNCATE"
        return f"{what} on {_obj(ev)}, which holds personal data"
    return None


def _r17_audit_tamper(ev, ctx):
    if ev.flags.get("audit_disabled") or ev.flags.get("log_cleared"):
        return f"auditing on {ev.source_kind} was switched off or its log cleared by {ev.actor.id or 'unknown'}"
    return None


def _r18_first_touch_bulk(ev, ctx):
    if (_is_db(ev) and ctx.pii_categories and _is_human(ev) and ctx.first_touch
            and ev.action == "read" and (ev.volume.rows or 0) >= FIRST_TOUCH_ROWS):
        return f"{ev.actor.id} read {ev.volume.rows} rows from {_obj(ev)} the first time they touched it"
    return None


def _r19_mass_share(ev, ctx):
    if (ev.source_kind in vocab.FILE_KINDS and ev.action in ("share_external", "permission_change")
            and (ev.volume.files or 0) >= max(5, ctx.bulk_file_threshold // 5)):
        return f"sharing changed on {ev.volume.files} files at once by {ev.actor.id}"
    return None


def _r20_untrusted_network(ev, ctx):
    ip = ev.actor.ip
    if (ctx.trusted_ip_prefixes and ip and _is_db(ev) and ctx.pii_categories and _is_human(ev)
            and ev.action in ("read", "export")
            and not any(ip.startswith(p) for p in ctx.trusted_ip_prefixes)):
        return f"{ev.actor.id} read {_obj(ev)} from {ip}, outside the office and VPN ranges"
    return None


FAILED_LOGIN_LIMIT = 5
OFF_HOURS_MIN_VOLUME = 1_000
LARGE_TRANSFER_BYTES = 100_000_000
FIRST_TOUCH_ROWS = 1_000

RULES = RULES + (
    Rule("R12", "Repeated failed logins", "medium", "T1110", vocab.STAGE_ACCESS, "any", _r12_failed_logins),
    Rule("R13", "Bulk use of personal data outside business hours", "low", "T1078", vocab.STAGE_COLLECTION, "any", _r13_off_hours),
    Rule("R14", "Service account acting outside its declared job", "medium", "T1078", vocab.STAGE_PRIVILEGE, "any", _r14_service_off_script),
    Rule("R15", "Large transfer (100 MB+) of personal data", "high", "T1030", vocab.STAGE_EXFILTRATION, "any", _r15_large_transfer),
    Rule("R16", "DROP or TRUNCATE on a PII table", "high", "T1485", vocab.STAGE_IMPACT, "db", _r16_drop_truncate),
    Rule("R17", "Auditing switched off or log cleared", "high", "T1562", vocab.STAGE_IMPACT, "any", _r17_audit_tamper),
    Rule("R18", "First-ever access to a PII table with a bulk read", "medium", "T1213", vocab.STAGE_COLLECTION, "db", _r18_first_touch_bulk),
    Rule("R19", "Sharing changed on many files at once", "high", "T1567", vocab.STAGE_EXFILTRATION, "files", _r19_mass_share),
    Rule("R20", "PII table read from outside trusted networks", "medium", "T1133", vocab.STAGE_ACCESS, "db", _r20_untrusted_network),
)
RULES_BY_ID = {r.rule_id: r for r in RULES}


def evaluate(ev: NormalisedEvent, ctx: RuleContext, *, disabled: frozenset[str] = frozenset(),
             overrides: dict[str, str] | None = None) -> list[RuleHit]:
    overrides = overrides or {}
    hits: list[RuleHit] = []
    for rule in RULES:
        if rule.rule_id in disabled:
            continue
        reason = rule.check(ev, ctx)
        if reason:
            hits.append(RuleHit(rule, reason, overrides.get(rule.rule_id) or rule.severity))
    return hits


def suppression_reason(ev: NormalisedEvent, ctx: RuleContext, scheduled_jobs: list[dict]) -> str | None:
    """Known maintenance and approved jobs are suppressed -- recorded, not alerted.
    A canary hit is never suppressed: nothing legitimate touches a canary."""
    actor = _actor(ev)
    allowed = ctx.service_accounts.get(actor)
    if allowed is not None and (not allowed or ev.action in allowed):
        return f"approved service account {ev.actor.id} doing {ev.action}"
    for job in scheduled_jobs or []:
        if (str(job.get("actor") or "").lower() == actor
                and (not job.get("action") or job.get("action") == ev.action)
                and (not job.get("object") or str(job.get("object")).lower() == (ev.object.ref or "").lower())):
            return f"approved scheduled job for {ev.actor.id}"
    if ctx.in_maintenance:
        return "inside a declared maintenance window"
    return None


def in_window(moment: datetime, windows: list[dict]) -> bool:
    for w in windows or []:
        try:
            if "start" in w and "end" in w:
                start = datetime.fromisoformat(str(w["start"]).replace("Z", "+00:00"))
                end = datetime.fromisoformat(str(w["end"]).replace("Z", "+00:00"))
                if start <= moment <= end:
                    return True
            elif "weekday" in w:
                if (moment.weekday() == int(w["weekday"])
                        and int(w.get("from_hour", 0)) <= moment.hour < int(w.get("to_hour", 24))):
                    return True
        except (TypeError, ValueError):
            continue
    return False

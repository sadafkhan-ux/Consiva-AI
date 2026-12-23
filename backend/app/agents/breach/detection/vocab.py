"""Fixed vocabulary for the Breach Detection agent."""

SOURCE_KINDS = frozenset({
    "postgres", "sqlserver", "mysql", "rds", "azure_sql", "cloud_sql",
    "gdrive", "m365", "salesforce", "crm", "s3", "hims", "other",
})
DB_KINDS = frozenset({"postgres", "sqlserver", "mysql", "rds", "azure_sql", "cloud_sql", "hims"})
FILE_KINDS = frozenset({"gdrive", "m365", "s3"})

ACTIONS = frozenset({
    "read", "export", "share_external", "download", "write", "delete",
    "permission_change", "login", "login_failed", "schema_read",
})
ACTOR_TYPES = frozenset({"human", "service", "unknown"})
OBJECT_KINDS = frozenset({"table", "file", "report", "account"})

SEVERITIES = ("low", "medium", "high", "critical")
SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}

# Kill-chain stages, used for correlation. A chain across several stages scores higher
# than any one step alone.
STAGE_ACCESS = "access"
STAGE_DISCOVERY = "discovery"
STAGE_PRIVILEGE = "privilege"
STAGE_COLLECTION = "collection"
STAGE_EXFILTRATION = "exfiltration"
STAGE_IMPACT = "impact"
STAGE_ORDER = (STAGE_ACCESS, STAGE_DISCOVERY, STAGE_PRIVILEGE, STAGE_COLLECTION,
               STAGE_EXFILTRATION, STAGE_IMPACT)

CORRELATION_WINDOW_MINUTES = 60
BASELINE_MIN_DAYS = 14          # anomaly alerts stay off until this much history exists
BASELINE_Z_THRESHOLD = 3.0
SOURCE_SILENCE_MINUTES = 60     # a source silent this long raises a monitoring gap

INCIDENT_STATUSES = frozenset({
    "open", "acknowledged", "escalated", "opened_in_agent4", "dismissed", "false_positive",
})
FEEDBACK_LABELS = frozenset({"true_positive", "false_positive", "benign_expected"})

# Severity -> default minutes to acknowledge before escalating to the next level.
DEFAULT_ACK_MINUTES = {"critical": 15, "high": 60, "medium": 240, "low": 1440}

AUDIT_ENTITY = "bd_incident"

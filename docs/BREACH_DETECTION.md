# Breach Detection (part of the Breach agent)

Breach Detection watches activity on personal data and raises a **suspected**-breach alert within seconds of an event batch arriving. It only detects and alerts: it does not block or contain anything, and it does not notify a regulator. A person decides whether an alert becomes a Breach Response incident.

Built from the build plan of 4 Dec 2026. No other agent's code is changed. Detection only *reads* the ROPA schema baselines, which are the same inventory Breach Response already uses.

| Part | Where |
|---|---|
| Detection code | `backend/app/agents/breach/detection/` (vocab, models, normalise, inventory, rules, scoring, service, operations, handoff) |
| API (30 routes) | `backend/app/api/v1/routes/breach_detection.py`, under `/api/v1/breach-detection` |
| Database | `backend/migrations/0070_breach_detection.sql`: 14 `bd_` tables, each with forced row-level security |
| Collector (Postgres) | `collector/` (Python, Dockerfile, README, tests) |
| Screen | `frontend/src/components/BreachDetectionPanel.tsx`, shown at the top of the Breach tab |
| Tests | `backend/tests/test_breach_detection.py`, `collector/tests/test_pgaudit.py` (pure logic: no DB, network or LLM) |

Changes to existing files:
- `app/api/v1/router.py`: 4 lines added to register the routes.
- `BreachConsole.tsx`: the panel is rendered at the top, and the intake hint no longer says "does not monitor".

## Flow

1. **Register a source** (screen: Sources, or `POST /sources`).
   - For a database, use the ROPA source name. Breach Response then links the affected system to its data map.
   - A `collector` source shows the org id, source id and token **once**. Only a hash of the token is stored.
2. **Check audit readiness** (`GET /sources/readiness`). Each source shows audit on, off or partial, what Consiva can and cannot see, and the exact steps to turn auditing on (pgaudit, SQL Server audit spec, MySQL audit plugin, cloud audit, Workspace or M365 consent).
3. **Collector** (`collector/`). It runs next to the database and connects outbound over HTTPS only. It tails the Postgres csvlog and parses pgaudit and connection lines. The SQL text is read only inside the client network: what leaves is the action, flags (export command, no WHERE, paginated read, GRANT, DROP/TRUNCATE, audit switched off, schema enumeration), a query fingerprint without literals, and a pointer to the log line. Its endpoints:
   - `POST /collectors/{id}/events`: events plus 1-minute aggregates. Idempotent by `batch_id`.
   - `POST /collectors/{id}/heartbeat`: every minute. Reports audit status and receives open evidence requests.
   - `POST /collectors/{id}/snapshots`: every 15 minutes. Sends row counts, sizes and column-layout hashes.

   Collector requests carry `X-Org-Id` and `X-Collector-Token`.
4. **Other ways in:**
   - `POST /sources/{id}/events` (signed in) takes normalised events.
   - `POST /sources/{id}/saas-records` takes raw Google Workspace Admin Reports items or M365 Management Activity records and converts them.
5. **PII lookup.** Tables are looked up in the ROPA schema baselines; files use the categories from a file PII scan. Only events on personal-data objects (plus logins and canary touches) are stored.
6. **Detect:**
   - 20 rules (R01–R20, each with a MITRE ATT&CK id).
   - Canaries (R10, always critical).
   - Behaviour baseline B01: a z-score of hourly volume per user × PII object. It stays off until 14 days of history exist.
   - Snapshot monitor (S01–S04): table dropped, 20%+ rows lost, column layout changed, values suddenly look encrypted. It cannot see reads or theft, and says so.
   - Monitoring gap (H01): a source silent for 60 minutes or more.
   - Auditing switched from on to off.
7. **Score.** Score = strength × sensitivity × volume, on a 0–100 scale. Government ID, financial, health and credential data score 1.0; contact data scores 0.4.
   - When a whole-table action (export, read with no WHERE, paginated full read, DROP/TRUNCATE) arrives without a row count, the table's latest snapshot row count is used as the upper bound.
   - If there is no snapshot either, the action is scored as if about 1,000 people were involved, but no number of people is shown. An Aadhaar-table export is therefore never "medium" just because pg_stat_statements is off.
   - `inputs.volume_basis` records which basis was used: `rows`, `snapshot_row_count`, `unknown_whole_table` or `unknown`.
8. **Suppress.** Approved service accounts, scheduled jobs and maintenance windows from the context form are recorded but do not alert. Canaries are never suppressed.
9. **Correlate.** Signals for one user within 60 minutes form one alert. Each extra kill-chain stage adds 25% to the score.
   - The same rule on the same user and object within 60 minutes is folded into one signal ("seen N times"), keeping the highest score and people estimate. A repeat that comes after a person has decided on the alert starts a new signal.
   - The summary always says SUSPECTED. Its times are in the client's local time from the context form (`business_hours.utc_offset_minutes`, default IST) and are labelled with the zone. The screen labels its times with the browser's zone.
10. **Notify and escalate.** A notification row is created for each escalation-chain contact, with an acknowledgement deadline per severity (critical 15 min, high 60, medium 240, low 1440). Every collector heartbeat runs the gap check, escalation and evidence-request expiry, so no scheduler change was needed. `POST /sources/health-check` runs the same sweep by hand.
11. **Evidence pull** (`POST /alerts/{id}/evidence-requests`). A person asks for the raw log lines of this alert's user, object and window (at most 24 hours). The collector answers on its next heartbeat. Lines are redacted for secrets on arrival.
12. **Open incident** (`POST /alerts/{id}/open-incident`, done by a person). This creates the Breach Response incident through its own `create_incident` with:
    - the real `occurred_at` and `detected_at`
    - the source and initial severity
    - idempotency key `bd:{alert id}`, so clicking twice never creates two incidents
    - one evidence row per signal
    - one affected system per source
    - the pulled log lines (and any lines that arrive later)
13. **Feedback.** Mark an alert true positive, false positive or expected activity, with a reason. This feeds the weekly tuning review.
14. **AI summary** (optional, `POST /alerts/{id}/summarise`). It is off unless `BREACH_DETECTION_LLM_SUMMARY=1`. The user's identity is masked before sending, and the template is kept on any failure. The model writes words only; it decides nothing.

## Rules

| ID | Rule | Severity | ATT&CK |
|---|---|---|---|
| R01 | Export command on a PII table | high | T1048 |
| R02 | SELECT with no WHERE on a PII table by a person | medium | T1213 |
| R03 | Paginated full-table read on a PII table | high | T1213 |
| R04 | Schema enumeration by a non-admin | medium | T1082 |
| R05 | New user, role or GRANT on a PII table outside a change window | high | T1098 |
| R06 | Mass DELETE or UPDATE on a PII table | high | T1485 |
| R07 | Login from an IP or country never seen for this user | medium | T1078 |
| R08 | File holding PII shared with anyone or an outside domain | high | T1567 |
| R09 | Bulk download of files holding PII | high | T1530 |
| R10 | Canary record or credential touched | critical | T1078 |
| R11 | Bulk read of a PII table by a person | high | T1213 |
| R12 | 5+ failed logins in 10 minutes | medium | T1110 |
| R13 | Bulk use of personal data outside business hours | low | T1078 |
| R14 | Service account acting outside its declared job | medium | T1078 |
| R15 | Transfer of 100 MB or more of personal data | high | T1030 |
| R16 | DROP or TRUNCATE on a PII table | high | T1485 |
| R17 | Auditing switched off or log cleared | high | T1562 |
| R18 | First-ever access to a PII table with a bulk read | medium | T1213 |
| R19 | Sharing changed on many files at once | high | T1567 |
| R20 | PII table read from outside office/VPN ranges | medium | T1133 |
| B01 | Unusual volume vs the user's 14-day baseline | from score | T1213 |
| S01–S04 | Snapshot: dropped table, row loss, schema change, encryption | high / high / medium / critical | T1485, T1486 |
| H01 | Monitoring gap | high | T1562 |

Each tenant can turn a rule off or change its severity in the screen's Rules view or with `PATCH /rules/{id}`.

## Decisions taken

- **PII source of truth:** the ROPA schema baselines, the inventory Breach Response already uses, so both parts agree. The Purpose Classifier is not touched.
- **Hub:** the collector posts straight to this API, which is the plan's fallback. Moving it behind the Integration Hub later changes only the URL.
- **Collector language:** Python, like the backend.

## Not built yet

- **Collectors for SQL Server, MySQL, RDS, Azure SQL and Cloud SQL.** Their events can already be posted in the common format.
- **SaaS polling.** Google Workspace and M365 are converted here, but nothing polls their APIs yet. That needs OAuth app registration and client consent.
- **File PII scanning** for Drive, SharePoint and S3.
- **Peer-group baselines** for service accounts, Isolation Forest and sequence models (planned after MVP).
- **Real notification delivery** by email, SMS or Slack/Teams. Rows stay `queued` and are visible in Consiva.
- **Canary mail domain and phone number.** A hit is recorded with `POST /canaries/{id}/hit` until those exist.
- **Retention purge** (`service.purge_expired`). It is written but nothing calls it on a schedule.
- **Collector image signing** and gzip request bodies.

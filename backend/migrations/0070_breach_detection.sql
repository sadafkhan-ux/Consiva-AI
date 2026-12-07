-- Breach Detection agent (build plan of 4 Dec 2026): activity events in, suspected-breach
-- alerts out, and a person-confirmed hand-off to Agent 4 (Breach Response).
--
-- Additive only and idempotent. No existing table, constraint or row is touched; Agent 4's
-- tables are referenced by id in bd_incidents.agent4_incident_id with no foreign key, so
-- this migration cannot change Agent 4's behaviour in any way.
--
-- PII source of truth: detection reads the SAME inventory Agent 4 already uses -- the
-- ROPA schema baselines (ropa_schema_baselines.classifications). That resolves the plan's
-- "one decision needed": both agents look at one inventory and cannot disagree about which
-- personal data a table holds.
--
-- Every table is tenant-scoped by org_id with FORCE row-level security, matching 0018/0026.

-- ── Activity sources (collector or SaaS connector) and their health ────────────────
create table if not exists bd_sources (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    name               text not null,                -- matches ropa_data_sources.name when it is a known DB
    source_kind        text not null check (source_kind in (
                           'postgres','sqlserver','mysql','rds','azure_sql','cloud_sql',
                           'gdrive','m365','salesforce','crm','s3','hims','other')),
    delivery           text not null default 'collector'
                           check (delivery in ('collector','api_poll','direct')),
    -- sha256 of the per-source collector token. The token itself is shown once and
    -- never stored.
    token_hash         text,
    audit_status       text not null default 'unknown'
                           check (audit_status in ('on','off','partial','unknown')),
    audit_note         text,
    watched_objects    jsonb not null default '[]'::jsonb,
    enabled            boolean not null default true,
    last_heartbeat_at  timestamptz,
    created_at         timestamptz not null default now(),
    unique (org_id, name)
);
create index if not exists bd_sources_org_idx on bd_sources (org_id);

create table if not exists bd_source_health (
    source_id          uuid primary key references bd_sources(id) on delete cascade,
    org_id             uuid not null,
    last_event_at      timestamptz,
    last_batch_at      timestamptz,
    events_last_hour   integer not null default 0,
    lag_seconds        integer,
    gap_alerted_at     timestamptz,
    updated_at         timestamptz not null default now()
);
create index if not exists bd_source_health_org_idx on bd_source_health (org_id);

-- Idempotent ingest: a collector that retries a batch must not double-count it.
create table if not exists bd_ingest_batches (
    org_id             uuid not null,
    source_id          uuid not null references bd_sources(id) on delete cascade,
    batch_id           text not null,
    event_count        integer not null,
    received_at        timestamptz not null default now(),
    primary key (org_id, source_id, batch_id)
);

-- ── Client context form: what is normal here ───────────────────────────────────────
create table if not exists bd_context (
    org_id             uuid primary key,
    service_accounts   jsonb not null default '[]'::jsonb,   -- [{"id":..,"purpose":..,"allowed_actions":[..]}]
    admin_users        jsonb not null default '[]'::jsonb,   -- ["dba@client.com", ...]
    scheduled_jobs     jsonb not null default '[]'::jsonb,   -- [{"actor":..,"action":..,"object":..}]
    maintenance_windows jsonb not null default '[]'::jsonb,  -- [{"start":iso,"end":iso}] or {"weekday":0-6,"from_hour":..,"to_hour":..}
    trusted_ip_prefixes jsonb not null default '[]'::jsonb,  -- office / VPN ranges as prefixes
    business_hours     jsonb not null default '{"from_hour":9,"to_hour":19}'::jsonb,
    escalation_chain   jsonb not null default '[]'::jsonb,   -- [{"level":1,"name":..,"email":..,"phone":..,"chat":..}]
    ack_minutes        jsonb not null default '{"critical":15,"high":60,"medium":240,"low":1440}'::jsonb,
    bulk_row_threshold integer not null default 10000,
    bulk_file_threshold integer not null default 50,
    updated_by_user_id uuid,
    updated_at         timestamptz not null default now()
);

-- ── Events, aggregates, baselines ──────────────────────────────────────────────────
create table if not exists bd_events (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    event_id           text not null,
    source_id          uuid references bd_sources(id) on delete set null,
    source_kind        text not null,
    occurred_at        timestamptz not null,
    actor_id           text,
    actor_type         text,
    actor_ip           text,
    actor_geo          text,
    action             text not null,
    object_kind        text,
    object_ref         text,
    pii_categories     jsonb not null default '[]'::jsonb,
    rows_count         bigint,
    files_count        integer,
    bytes_count        bigint,
    query_shape        text,
    raw_ref            text,                       -- pointer at the client, never the raw text
    received_at        timestamptz not null default now(),
    unique (org_id, event_id)
);
create index if not exists bd_events_org_time_idx on bd_events (org_id, occurred_at desc);
create index if not exists bd_events_actor_idx on bd_events (org_id, actor_id, occurred_at desc);

create table if not exists bd_aggregates (
    org_id             uuid not null,
    actor_id           text not null,
    object_ref         text not null,
    hour_start         timestamptz not null,
    events             integer not null default 0,
    rows_read          bigint not null default 0,
    files_read         integer not null default 0,
    query_shapes       jsonb not null default '[]'::jsonb,
    primary key (org_id, actor_id, object_ref, hour_start)
);

create table if not exists bd_baselines (
    org_id             uuid not null,
    actor_id           text not null,
    object_ref         text not null,             -- '*' for per-actor login profile
    features           jsonb not null default '{}'::jsonb,
    first_seen_at      timestamptz not null default now(),
    updated_at         timestamptz not null default now(),
    primary key (org_id, actor_id, object_ref)
);

-- ── Rules (per-tenant enable flag; definitions live in code) ───────────────────────
create table if not exists bd_rules (
    org_id             uuid not null,
    rule_id            text not null,
    enabled            boolean not null default true,
    severity_override  text check (severity_override in ('low','medium','high','critical')),
    updated_by_user_id uuid,
    updated_at         timestamptz not null default now(),
    primary key (org_id, rule_id)
);

-- ── Signals → correlated incidents (alerts) ────────────────────────────────────────
create table if not exists bd_incidents (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    reference          text not null,              -- DET-xxxxxxxx
    actor_id           text,
    status             text not null default 'open'
                           check (status in ('open','acknowledged','escalated','opened_in_agent4',
                                             'dismissed','false_positive')),
    severity           text not null check (severity in ('low','medium','high','critical')),
    score              double precision not null default 0,
    title              text not null,
    summary            text not null,              -- always worded as SUSPECTED
    summary_method     text not null default 'template',
    objects            jsonb not null default '[]'::jsonb,
    stages             jsonb not null default '[]'::jsonb,
    pii_categories     jsonb not null default '[]'::jsonb,
    estimated_people   bigint,
    first_event_at     timestamptz not null,
    last_event_at      timestamptz not null,
    acknowledged_by_user_id uuid,
    acknowledged_at    timestamptz,
    agent4_incident_id uuid,                       -- set only when a person opens it in Agent 4
    opened_by_user_id  uuid,
    opened_at          timestamptz,
    created_at         timestamptz not null default now(),
    updated_at         timestamptz not null default now()
);
create index if not exists bd_incidents_org_idx on bd_incidents (org_id, status, last_event_at desc);
create index if not exists bd_incidents_actor_idx on bd_incidents (org_id, actor_id, last_event_at desc);

create table if not exists bd_signals (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    incident_id        uuid references bd_incidents(id) on delete set null,
    detector           text not null check (detector in ('rule','baseline','canary','snapshot','health')),
    rule_id            text,
    attack_technique   text,
    severity           text not null check (severity in ('low','medium','high','critical')),
    score              double precision not null,
    stage              text,
    title              text not null,
    reason             text not null,
    actor_id           text,
    object_ref         text,
    event_ref          text,
    inputs             jsonb not null default '{}'::jsonb,
    suppressed         boolean not null default false,
    suppressed_reason  text,
    occurred_at        timestamptz not null,
    created_at         timestamptz not null default now()
);
create index if not exists bd_signals_org_idx on bd_signals (org_id, occurred_at desc);
create index if not exists bd_signals_incident_idx on bd_signals (incident_id);

-- ── Canaries ───────────────────────────────────────────────────────────────────────
create table if not exists bd_canaries (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    kind               text not null check (kind in ('record','db_user','api_key')),
    identifier         text not null,              -- canary email / db username / key fingerprint
    placed_in          text,                       -- where the client put it (table, sheet, file)
    last_verified_at   timestamptz,
    last_hit_at        timestamptz,
    active             boolean not null default true,
    created_at         timestamptz not null default now(),
    unique (org_id, identifier)
);

-- ── Notifications and feedback ─────────────────────────────────────────────────────
create table if not exists bd_notifications (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    incident_id        uuid not null references bd_incidents(id) on delete cascade,
    level              integer not null default 1,
    recipient          text,
    channel            text not null default 'in_app',
    -- No outbound provider is wired: 'queued' means "visible in Consiva, not delivered
    -- by email/SMS/chat". It is never marked delivered by this code.
    delivery_status    text not null default 'queued' check (delivery_status in ('queued','delivered','failed')),
    ack_due_at         timestamptz,
    acknowledged_by_user_id uuid,
    acknowledged_at    timestamptz,
    created_at         timestamptz not null default now()
);
create index if not exists bd_notifications_incident_idx on bd_notifications (incident_id);

create table if not exists bd_feedback (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    incident_id        uuid not null references bd_incidents(id) on delete cascade,
    label              text not null check (label in ('true_positive','false_positive','benign_expected')),
    reason             text not null,
    created_by_user_id uuid,
    created_at         timestamptz not null default now()
);

-- ── On-demand evidence pull (plan, Hub change 4) ───────────────────────────────────
-- After an alert, a person asks the collector for the raw log lines of ONE user, object
-- and time window. The collector polls for open requests and posts the lines back. Raw
-- lines never leave the client any other way.
create table if not exists bd_evidence_requests (
    id                 uuid primary key default gen_random_uuid(),
    org_id             uuid not null,
    incident_id        uuid not null references bd_incidents(id) on delete cascade,
    source_id          uuid not null references bd_sources(id) on delete cascade,
    actor_id           text,
    object_ref         text,
    window_start       timestamptz not null,
    window_end         timestamptz not null,
    status             text not null default 'pending'
                           check (status in ('pending','fulfilled','failed','expired')),
    lines              jsonb not null default '[]'::jsonb,
    line_count         integer not null default 0,
    secrets_redacted   boolean not null default false,
    error              text,
    requested_by_user_id uuid,
    requested_at       timestamptz not null default now(),
    fulfilled_at       timestamptz,
    check (window_end > window_start and window_end - window_start <= interval '24 hours')
);
create index if not exists bd_evidence_requests_src_idx on bd_evidence_requests (org_id, source_id, status);

-- ── Row-level security, same shape as 0026 ─────────────────────────────────────────
do $$
declare
    t text;
begin
    if to_regprocedure('current_org_id()') is null then
        raise notice 'bd tables: current_org_id() not present -- row-level security NOT enabled.';
        return;
    end if;
    foreach t in array array[
        'bd_sources','bd_source_health','bd_ingest_batches','bd_context','bd_events',
        'bd_aggregates','bd_baselines','bd_rules','bd_incidents','bd_signals',
        'bd_canaries','bd_notifications','bd_feedback','bd_evidence_requests']
    loop
        execute format('alter table %I enable row level security', t);
        execute format('alter table %I force row level security', t);
        execute format('drop policy if exists tenant_isolation on %I', t);
        execute format(
            'create policy tenant_isolation on %I using (org_id = current_org_id()) '
            'with check (org_id = current_org_id())', t);
        if exists (select 1 from pg_roles where rolname = 'consiva_app') then
            execute format('grant select, insert, update, delete on %I to consiva_app', t);
        end if;
    end loop;
end $$;

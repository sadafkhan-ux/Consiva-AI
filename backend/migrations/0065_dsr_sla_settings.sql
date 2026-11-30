-- DSR (Agent 3): response deadlines per request type, set by each organisation.
--
-- Until now every case got the same 30 days, whatever was asked. The obligations differ:
--   * a grievance must be answered within a period not exceeding 90 days (DPDP Rules 2025,
--     Rule 14 -- scheduled to commence on 13 May 2027), so its deadline may never be set above 90;
--   * the other rights carry no fixed statutory period, and each organisation commits to its own.
-- The code holds the defaults (sla_service.DEFAULT_SLA_DAYS_BY_TYPE); a row here is an
-- organisation's own choice for one type, replacing the default for that type only.
--
-- Additive only; idempotent. No existing row changes: a case's due date is recomputed only when it
-- is classified (or re-classified) after this exists.

create table if not exists dsr_sla_settings (
    id uuid primary key default gen_random_uuid(),
    org_id uuid not null,
    request_type text not null,
    sla_days integer not null check (sla_days > 0 and sla_days <= 365),
    updated_by_user_id uuid,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (org_id, request_type)
);

create index if not exists dsr_sla_settings_org_id_idx on dsr_sla_settings (org_id);

alter table dsr_sla_settings enable row level security;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = current_schema()
          and tablename = 'dsr_sla_settings'
          and policyname = 'tenant_isolation'
    ) then
        create policy tenant_isolation on dsr_sla_settings
            using (org_id = current_org_id());
    end if;
end
$$;

-- DSR (Agent 3): passing an erasure or correction on to the processors who received the data.
--
-- Deleting or correcting a person's record in the organisation's own systems is half the job when
-- the same data was shared with a Data Processor (a mail provider, a CRM vendor, a payment
-- gateway): the organisation must cause the processor to erase or correct it too. The agent
-- cannot do that itself -- it has no access to a vendor's systems -- so each processor becomes a
-- tracked task: who must act, on what, whether they were told, and whether they confirmed.
--
-- Tasks are generated from the organisation's APPROVED processing records (Agent 2's ROPA, read
-- only) for the tables where an erasure or correction was actually carried out and verified.
-- A case cannot be completed while a processor has not even been told; a request that was sent
-- but not yet confirmed is allowed, and the letter says so.
--
-- Additive only; idempotent.

create table if not exists dsr_processor_tasks (
    id uuid primary key default gen_random_uuid(),
    org_id uuid not null,
    request_id uuid not null references dsr_requests(id),
    processor_name text not null,
    processor_role text,
    operation text not null check (operation in ('erase','correct')),
    data_shared jsonb not null default '[]'::jsonb,
    tables jsonb not null default '[]'::jsonb,
    ropa_record_id uuid,
    status text not null default 'pending'
        check (status in ('pending','notified','confirmed','not_applicable')),
    contact text,
    note text,
    notified_at timestamptz,
    confirmed_at timestamptz,
    decided_by_user_id uuid,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (request_id, processor_name, operation)
);

create index if not exists dsr_processor_tasks_org_id_idx on dsr_processor_tasks (org_id);
create index if not exists dsr_processor_tasks_request_idx on dsr_processor_tasks (request_id);

alter table dsr_processor_tasks enable row level security;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = current_schema()
          and tablename = 'dsr_processor_tasks'
          and policyname = 'tenant_isolation'
    ) then
        create policy tenant_isolation on dsr_processor_tasks
            using (org_id = current_org_id());
    end if;
end
$$;

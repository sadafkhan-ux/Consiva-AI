-- DSR (Agent 3): nomination (DPDP Act s.14), requests made on someone else's behalf, and a
-- person's written outcome for cases that are handled by a person rather than by a data action.
--
-- 1. `nomination` request type. A Data Principal may nominate another individual to exercise
--    their rights in the event of their death or incapacity (s.14). The nomination itself is a
--    record the organisation keeps (dsr_nominations), not a search of anyone's data.
--
-- 2. Acting for someone else. A request may come from a nominee (after the principal's death or
--    incapacity), a parent or lawful guardian (a child, or a person with a disability), or an
--    authorised agent. The person the organisation talks to is then the REPRESENTATIVE, while
--    the records searched are still the principal's. Two separate checks follow:
--      identity  -- the representative is who they say they are (the existing verification);
--      authority -- they are entitled to act for the principal (new: authority_status).
--    Nothing is searched until both pass. A request from the principal themself needs no
--    authority check ('not_required'), so every existing row stays exactly as it behaves today.
--
-- 3. resolution_note. A grievance (and a nomination) is handled by a person. There was no way to
--    record what that person decided, so such a case could not move on to its response. The note
--    is written FOR the requester and is quoted in the response letter.
--
-- Additive only; idempotent. Every existing request_type value stays legal; every new column is
-- nullable or has a default that describes existing rows correctly.

-- ── request_type: add 'nomination' (replaces 0038's CHECK, looked up by what it constrains) ───
do $$
declare
    c record;
begin
    for c in
        select conname
        from pg_constraint
        where conrelid = 'dsr_requests'::regclass
          and contype = 'c'
          and pg_get_constraintdef(oid) ilike '%request_type%'
    loop
        execute format('alter table dsr_requests drop constraint %I', c.conname);
    end loop;
end
$$;

alter table dsr_requests add constraint dsr_requests_request_type_check
    check (request_type in (
        'unclassified','access','correction','deletion','export','information',
        'withdraw_consent','grievance','nomination','other'
    ));

-- ── Who is asking, and on whose authority ────────────────────────────────────────────────
alter table dsr_requests add column if not exists requester_role text not null default 'self';
alter table dsr_requests add column if not exists representative_name text;
alter table dsr_requests add column if not exists representative_email text;
alter table dsr_requests add column if not exists representative_phone text;
alter table dsr_requests add column if not exists representative_relationship text;
alter table dsr_requests add column if not exists authority_status text not null default 'not_required';
alter table dsr_requests add column if not exists authority_method text;
alter table dsr_requests add column if not exists authority_reference text;
alter table dsr_requests add column if not exists authority_note text;
alter table dsr_requests add column if not exists authority_verified_by_user_id uuid;
alter table dsr_requests add column if not exists authority_verified_at timestamptz;
alter table dsr_requests add column if not exists resolution_note text;

do $$
begin
    if not exists (select 1 from pg_constraint where conname = 'dsr_requests_requester_role_check') then
        alter table dsr_requests add constraint dsr_requests_requester_role_check
            check (requester_role in ('self','nominee','guardian','authorised_agent'));
    end if;
    if not exists (select 1 from pg_constraint where conname = 'dsr_requests_authority_status_check') then
        alter table dsr_requests add constraint dsr_requests_authority_status_check
            check (authority_status in ('not_required','pending','verified','rejected'));
    end if;
end
$$;

-- ── dsr_nominations: who a principal has nominated (s.14) ────────────────────────────────
-- One active nomination per principal: registering a new one supersedes the previous one, and a
-- revocation ends it. Rows are never deleted, so the history of who was nominated when stays.
create table if not exists dsr_nominations (
    id uuid primary key default gen_random_uuid(),
    org_id uuid not null,
    principal_email text,
    principal_phone text,
    principal_reference text,
    nominee_name text not null,
    nominee_email text,
    nominee_phone text,
    nominee_relationship text,
    status text not null default 'active'
        check (status in ('active','revoked','superseded')),
    created_from_request_id uuid references dsr_requests(id),
    ended_by_request_id uuid references dsr_requests(id),
    created_by_user_id uuid,
    created_at timestamptz not null default now(),
    ended_at timestamptz
);

create index if not exists dsr_nominations_org_id_idx on dsr_nominations (org_id);
create index if not exists dsr_nominations_principal_email_idx
    on dsr_nominations (org_id, principal_email) where status = 'active';

-- The same tenant isolation every DSR table carries (0011, 0014).
alter table dsr_nominations enable row level security;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = current_schema()
          and tablename = 'dsr_nominations'
          and policyname = 'tenant_isolation'
    ) then
        create policy tenant_isolation on dsr_nominations
            using (org_id = current_org_id());
    end if;
end
$$;

-- DSR (Agent 3): messages sent to the person who made a request.
--
-- The agent prepared a verification code and a response letter but never delivered either: an
-- operator had to copy them out by hand. With a mail server configured (the same ALERT_SMTP_*
-- server the monitoring alerts use) they are now emailed to the requester -- or to the
-- representative when someone is acting for the data principal. Every attempt is recorded here,
-- honestly: 'sent' only when the mail server accepted the message, 'not_configured' when there is
-- no mail server, 'failed' with the reason otherwise.
--
-- What is NOT stored: a verification code (it exists only as a hash, on
-- dsr_identity_verifications) and the letter's text (it is on dsr_responses; a row here points
-- at it). The recipient address is the requester's own, already on the case.
--
-- Additive only; idempotent.

create table if not exists dsr_notifications (
    id uuid primary key default gen_random_uuid(),
    org_id uuid not null,
    request_id uuid not null references dsr_requests(id),
    kind text not null
        check (kind in ('acknowledgement','verification_code','response')),
    channel text not null default 'email' check (channel in ('email')),
    recipient text,
    subject text,
    response_id uuid references dsr_responses(id),
    status text not null check (status in ('sent','not_configured','failed')),
    reason text,
    created_by_user_id uuid,
    created_at timestamptz not null default now()
);

create index if not exists dsr_notifications_org_id_idx on dsr_notifications (org_id);
create index if not exists dsr_notifications_request_idx on dsr_notifications (request_id);

alter table dsr_notifications enable row level security;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = current_schema()
          and tablename = 'dsr_notifications'
          and policyname = 'tenant_isolation'
    ) then
        create policy tenant_isolation on dsr_notifications
            using (org_id = current_org_id());
    end if;
end
$$;

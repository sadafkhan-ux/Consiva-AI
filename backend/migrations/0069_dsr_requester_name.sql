-- DSR (Agent 3): the requester's name, as a second way to tell their records from someone else's.
--
-- A case is searched by email and phone. A shared family address, a recycled phone number or a
-- mistyped email in a CRM matches another person's rows, and an access response would then hand
-- that person's data to the requester. With a name on the case, a row found by email or phone is
-- only taken as the requester's own when the row's name column agrees (or, without one, when the
-- row's other identifier agrees); every other match goes to a reviewer before it is disclosed.
--
-- Optional: a case without a name is searched exactly as before, and its single-identifier
-- matches are sent for review. Additive and nullable; no existing row changes meaning.

alter table dsr_requests add column if not exists requester_name text;

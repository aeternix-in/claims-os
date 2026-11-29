-- Step 10: Engine 1 (Ingestion) - confidence per field, the quote it was read from, and the verify queue.
-- Run once, after 0009.

alter table extracted_fields add column confidence  numeric(4,3);          -- 0..1; null = read before step 10
alter table extracted_fields add column quote       text;                  -- exact words on the page the value came from
alter table extracted_fields add column sources     jsonb not null default '[]';  -- [{method, value, confidence}] every reader's view
alter table extracted_fields add column flags       jsonb not null default '[]';  -- ["readers_disagree", "invalid_date", ...]

-- the verify queue: below the threshold and not yet confirmed by a person
create index extracted_fields_verify on extracted_fields (hospital_id, confirmed, confidence)
  where confirmed = false;

alter table documents add column ai_status text;   -- null (not tried) | ok | skipped | error: <reason>

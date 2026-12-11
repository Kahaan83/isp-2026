-- Investigation task (Task 4.3). Plain Postgres 16 and Supabase.
-- The alerted transaction's canonical sender key (bank:account), written by whoever raises the
-- alert (score_batch, Task 6.1; the eval runner, Task 9.2). The worker never reads Parquet, so
-- this is how investigate_alert learns the case subject.
ALTER TABLE alerts ADD COLUMN sender_key text;

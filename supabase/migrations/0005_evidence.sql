-- Evidence tools (Task 2.1). Plain Postgres 16 and Supabase.
-- When true, get_transactions returns no memos for this case (the evaluation's clean run, §5.12).
ALTER TABLE cases ADD COLUMN suppress_memos boolean NOT NULL DEFAULT false;

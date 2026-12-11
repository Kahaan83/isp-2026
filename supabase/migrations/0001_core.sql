-- FraudLens core schema. Plain Postgres 16 (CI) and Supabase (demo): no Supabase-only SQL here.

CREATE TABLE app_users (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email        text UNIQUE NOT NULL,
    role         text NOT NULL CHECK (role IN ('analyst', 'reviewer', 'admin')),
    display_name text
);

CREATE TABLE model_versions (
    id         text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    metrics    jsonb NOT NULL DEFAULT '{}'::jsonb,
    params     jsonb NOT NULL DEFAULT '{}'::jsonb,
    data_hash  text,
    active     boolean NOT NULL DEFAULT false
);
-- At most one active model.
CREATE UNIQUE INDEX model_versions_one_active ON model_versions (active) WHERE active;

CREATE TABLE rules (
    id          text PRIMARY KEY,
    description text NOT NULL,
    params      jsonb NOT NULL DEFAULT '{}'::jsonb,
    enabled     boolean NOT NULL DEFAULT true
);

CREATE TABLE alerts (
    id             bigserial PRIMARY KEY,
    transaction_id text UNIQUE NOT NULL,
    ts             timestamp NOT NULL,
    score          real,
    rule_ids       text[] NOT NULL DEFAULT '{}',
    model_version  text REFERENCES model_versions (id),
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX alerts_ts ON alerts (ts);

CREATE TABLE cases (
    id                  bigserial PRIMARY KEY,
    alert_id            bigint UNIQUE NOT NULL REFERENCES alerts (id),
    status              text NOT NULL DEFAULT 'new',
    version             int NOT NULL DEFAULT 0,
    as_of               timestamp,
    subject_account_key text,
    assigned_to         uuid REFERENCES app_users (id),
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX cases_status ON cases (status);

CREATE TABLE tool_calls (
    id             bigserial PRIMARY KEY,
    case_id        bigint NOT NULL REFERENCES cases (id),
    step           int NOT NULL,
    tool           text NOT NULL,
    args           jsonb NOT NULL DEFAULT '{}'::jsonb,
    result_summary jsonb,
    latency_ms     int,
    provider       text,
    model          text,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tool_calls_case ON tool_calls (case_id, step);

CREATE TABLE reports (
    id             bigserial PRIMARY KEY,
    case_id        bigint NOT NULL REFERENCES cases (id),
    body           jsonb NOT NULL,
    prompt_version text,
    provider       text,
    model          text,
    valid          boolean NOT NULL DEFAULT false,
    errors         jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX reports_case ON reports (case_id, created_at);

CREATE TABLE decisions (
    id          bigserial PRIMARY KEY,
    case_id     bigint NOT NULL REFERENCES cases (id),
    actor       uuid REFERENCES app_users (id),
    action      text NOT NULL,
    reason      text,
    edited_body jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX decisions_case ON decisions (case_id, created_at);

CREATE TABLE strs (
    id            bigserial PRIMARY KEY,
    case_id       bigint UNIQUE NOT NULL REFERENCES cases (id),
    body          jsonb NOT NULL,
    status        text NOT NULL DEFAULT 'draft'
                  CHECK (status IN ('draft', 'signed_off', 'returned')),
    prepared_by   uuid REFERENCES app_users (id),
    signed_off_by uuid REFERENCES app_users (id),
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pseudonyms (
    case_id     bigint NOT NULL REFERENCES cases (id),
    alias       text NOT NULL,
    account_key text NOT NULL,
    PRIMARY KEY (case_id, alias),
    UNIQUE (case_id, account_key)
);

CREATE TABLE eval_runs (
    id          bigserial PRIMARY KEY,
    provider    text NOT NULL,
    model       text,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    metrics     jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE eval_items (
    run_id    bigint NOT NULL REFERENCES eval_runs (id),
    alert_id  bigint NOT NULL REFERENCES alerts (id),
    report_id bigint REFERENCES reports (id),
    outcome   jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (run_id, alert_id)
);

CREATE TABLE demo_clock (
    id             int PRIMARY KEY CHECK (id = 1),
    offset_seconds bigint NOT NULL DEFAULT 0
);
INSERT INTO demo_clock (id) VALUES (1);

-- Deny by default through Supabase's Data API (anon/authenticated roles). The backend connects as
-- the table owner and is unaffected; Supabase-specific policies belong in 9xxx_supabase_*.sql.
ALTER TABLE app_users      ENABLE ROW LEVEL SECURITY;
ALTER TABLE model_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE rules          ENABLE ROW LEVEL SECURITY;
ALTER TABLE alerts         ENABLE ROW LEVEL SECURITY;
ALTER TABLE cases          ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_calls     ENABLE ROW LEVEL SECURITY;
ALTER TABLE reports        ENABLE ROW LEVEL SECURITY;
ALTER TABLE decisions      ENABLE ROW LEVEL SECURITY;
ALTER TABLE strs           ENABLE ROW LEVEL SECURITY;
ALTER TABLE pseudonyms     ENABLE ROW LEVEL SECURITY;
ALTER TABLE eval_runs      ENABLE ROW LEVEL SECURITY;
ALTER TABLE eval_items     ENABLE ROW LEVEL SECURITY;
ALTER TABLE demo_clock     ENABLE ROW LEVEL SECURITY;

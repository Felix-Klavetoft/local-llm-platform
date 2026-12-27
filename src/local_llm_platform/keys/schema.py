SCHEMA = """
SELECT pg_advisory_xact_lock(hashtext('local_llm_platform schema'));

CREATE TABLE IF NOT EXISTS teams (
    name text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE teams
    ADD COLUMN IF NOT EXISTS requests_per_minute integer NOT NULL DEFAULT 60
        CHECK (requests_per_minute > 0),
    ADD COLUMN IF NOT EXISTS tokens_per_day integer NOT NULL DEFAULT 100000
        CHECK (tokens_per_day > 0),
    ADD COLUMN IF NOT EXISTS concurrent_requests integer NOT NULL DEFAULT 3
        CHECK (concurrent_requests > 0);

CREATE TABLE IF NOT EXISTS platform (
    is_only_row boolean PRIMARY KEY DEFAULT true CHECK (is_only_row),
    concurrent_requests integer NOT NULL DEFAULT 4 CHECK (concurrent_requests > 0),
    waiting_requests integer NOT NULL DEFAULT 4 CHECK (waiting_requests > 0)
);

INSERT INTO platform DEFAULT VALUES ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS keys (
    id text PRIMARY KEY,
    team text NOT NULL REFERENCES teams (name),
    hash bytea NOT NULL UNIQUE CHECK (octet_length(hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

CREATE TABLE IF NOT EXISTS usage (
    id uuid PRIMARY KEY,
    admitted_at timestamptz NOT NULL,
    team text NOT NULL REFERENCES teams (name),
    key_id text NOT NULL REFERENCES keys (id),
    version text NOT NULL,
    status text NOT NULL DEFAULT 'running' CHECK (status IN (
        'running', 'complete', 'failed', 'timed_out', 'hung_up', 'abandoned'
    )),
    prompt_tokens integer NOT NULL CHECK (prompt_tokens >= 0),
    answer_tokens integer NOT NULL CHECK (answer_tokens >= 0),
    is_estimated boolean NOT NULL DEFAULT true,
    seconds_to_first_byte double precision,
    seconds_total double precision
);

CREATE INDEX IF NOT EXISTS usage_of_team ON usage (team, admitted_at);

CREATE INDEX IF NOT EXISTS usage_running ON usage (admitted_at)
    WHERE status = 'running';

CREATE TABLE IF NOT EXISTS slots (
    id uuid PRIMARY KEY,
    team text NOT NULL REFERENCES teams (name),
    taken_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS queue (
    id uuid PRIMARY KEY,
    place bigint NOT NULL GENERATED ALWAYS AS IDENTITY,
    team text NOT NULL REFERENCES teams (name),
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS turned_away (
    key_id text PRIMARY KEY REFERENCES keys (id),
    turn bigint NOT NULL GENERATED ALWAYS AS IDENTITY,
    told_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS release (
    is_only_row boolean PRIMARY KEY DEFAULT true CHECK (is_only_row),
    owner bigint NOT NULL DEFAULT 0,
    written_by bigint,
    phase text NOT NULL DEFAULT 'steady'
        CHECK (phase IN ('steady', 'starting', 'testing', 'shifting')),
    active_version text NOT NULL
        CHECK (active_version ~ '^[a-z0-9][a-z0-9.-]{0,62}$'),
    candidate_version text
        CHECK (candidate_version ~ '^[a-z0-9][a-z0-9.-]{0,62}$'),
    candidate_share integer NOT NULL DEFAULT 0
        CHECK (candidate_share BETWEEN 0 AND 100),
    previous_version text
        CHECK (previous_version ~ '^[a-z0-9][a-z0-9.-]{0,62}$'),
    CHECK (candidate_version <> active_version),
    CHECK ((phase = 'steady') = (candidate_version IS NULL)),
    CHECK ((phase = 'shifting') = (candidate_share > 0))
);

CREATE OR REPLACE FUNCTION refuse_old_owner() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.written_by IS NULL OR NEW.written_by < OLD.owner THEN
        RAISE EXCEPTION 'the release has owner %, and this change is from %',
            OLD.owner, coalesce(NEW.written_by::text, 'nobody');
    END IF;
    NEW.owner := NEW.written_by;
    NEW.written_by := NULL;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER refuse_old_owner BEFORE UPDATE ON release
FOR EACH ROW EXECUTE FUNCTION refuse_old_owner();

CREATE TABLE IF NOT EXISTS release_requests (
    number integer PRIMARY KEY CHECK (number > 0),
    request jsonb NOT NULL,
    taken_at timestamptz NOT NULL DEFAULT now(),
    step integer NOT NULL DEFAULT 0,
    step_started_at timestamptz NOT NULL DEFAULT now(),
    trouble_since timestamptz,
    baseline jsonb,
    right_answers integer,
    ended_at timestamptz,
    result text CHECK (result IN ('released', 'stopped', 'skipped')),
    reason text,
    detail text,
    CHECK ((result IS NULL) = (ended_at IS NULL)),
    CHECK ((result IS NOT DISTINCT FROM 'stopped') = (reason IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_request_at_a_time
    ON release_requests ((true)) WHERE result IS NULL;
"""

ADD_FIRST_VERSION = """
INSERT INTO release (active_version) VALUES ($1) ON CONFLICT DO NOTHING
"""

ROLES = {
    "gateway": """
GRANT SELECT, INSERT, UPDATE ON teams, keys TO gateway;
GRANT SELECT, UPDATE ON platform TO gateway;
GRANT SELECT, INSERT, UPDATE, DELETE ON usage, queue, turned_away TO gateway;
GRANT SELECT, INSERT, DELETE ON slots TO gateway;
GRANT SELECT ON release TO gateway;
""",
    "controller": """
GRANT SELECT, UPDATE ON release TO controller;
GRANT SELECT, INSERT, UPDATE ON release_requests TO controller;
""",
}


def role(name: str) -> str:
    return f"""
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{name}') THEN
        CREATE ROLE {name};
    END IF;
END $$;

ALTER ROLE {name} WITH
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
{ROLES[name]}"""

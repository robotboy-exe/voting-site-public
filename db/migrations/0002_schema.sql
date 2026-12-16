-- db/migrations/0002_schema.sql
-- Core schema definition for Online Student Election.
-- Created by schema_owner.

-- 1. election table (singleton)
CREATE TABLE IF NOT EXISTS election (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    singleton_guard boolean NOT NULL DEFAULT true CHECK (singleton_guard = true),
    name text NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'closed')),
    window_minutes integer NOT NULL DEFAULT 480 CHECK (window_minutes > 0),
    session_minutes integer NOT NULL DEFAULT 20 CHECK (session_minutes > 0),
    grace_minutes integer NOT NULL DEFAULT 20 CHECK (grace_minutes >= 0),
    max_wrong_attempts integer NOT NULL DEFAULT 5 CHECK (max_wrong_attempts > 0),
    cooldown_minutes integer NOT NULL DEFAULT 15 CHECK (cooldown_minutes > 0),
    helpdesk_code_minutes integer NOT NULL DEFAULT 15 CHECK (helpdesk_code_minutes > 0),
    admin_idle_minutes integer NOT NULL DEFAULT 15 CHECK (admin_idle_minutes > 0),
    step_up_minutes integer NOT NULL DEFAULT 5 CHECK (step_up_minutes > 0),
    dispute_window_days integer NOT NULL DEFAULT 14 CHECK (dispute_window_days > 0),
    daily_send_cap integer NOT NULL DEFAULT 300 CHECK (daily_send_cap >= 1 AND daily_send_cap <= 300),
    scheduled_opens_at timestamptz NOT NULL,
    opens_at timestamptz NULL,
    closes_at timestamptz NULL,
    roster_frozen boolean NOT NULL DEFAULT false,
    roster_hash text NULL,
    ballot_hash text NULL,
    voter_count integer NULL,
    frozen_at timestamptz NULL,
    opened_at timestamptz NULL,
    closed_at timestamptz NULL,
    published_at timestamptz NULL,
    published_closes_at timestamptz NULL,
    published_window_minutes integer NULL,
    CONSTRAINT election_singleton_key UNIQUE (singleton_guard)
);

-- 2. position table
CREATE TABLE IF NOT EXISTS position (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    election_id uuid NOT NULL REFERENCES election(id),
    title text NOT NULL,
    display_order integer NOT NULL CHECK (display_order >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT position_election_order_key UNIQUE (election_id, display_order),
    CONSTRAINT position_election_title_key UNIQUE (election_id, title)
);

-- 3. choice table
CREATE TABLE IF NOT EXISTS choice (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    position_id uuid NOT NULL REFERENCES position(id),
    label text NOT NULL,
    is_abstain boolean NOT NULL DEFAULT false,
    display_order integer NOT NULL CHECK (display_order >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT choice_position_order_key UNIQUE (position_id, display_order),
    CONSTRAINT choice_position_label_key UNIQUE (position_id, label)
);

-- Ensure at most one abstain choice per position
CREATE UNIQUE INDEX IF NOT EXISTS choice_abstain_idx
    ON choice(position_id) WHERE is_abstain = true;

-- 4. voter table
CREATE TABLE IF NOT EXISTS voter (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    matric_number text NOT NULL UNIQUE,
    email text NOT NULL,
    has_voted boolean NOT NULL DEFAULT false
);

-- 5. voting_code table
CREATE TABLE IF NOT EXISTS voting_code (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    voter_id uuid NOT NULL REFERENCES voter(id),
    code_hmac bytea NOT NULL UNIQUE CHECK (octet_length(code_hmac) = 32),
    kind text NOT NULL CHECK (kind IN ('email', 'help_desk')),
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'used', 'void')),
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NULL,
    failed_attempts integer NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
    cooldown_until timestamptz NULL,
    issued_by text NOT NULL CHECK (issued_by IN ('sender', 'chairman'))
);

-- At most one active code per voter
CREATE UNIQUE INDEX IF NOT EXISTS voting_code_active_voter_idx
    ON voting_code(voter_id) WHERE state = 'active';

-- 6. voter_session table
CREATE TABLE IF NOT EXISTS voter_session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    voter_id uuid NOT NULL REFERENCES voter(id),
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'complete', 'void')),
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL
);

-- At most one active session per voter
CREATE UNIQUE INDEX IF NOT EXISTS voter_session_active_voter_idx
    ON voter_session(voter_id) WHERE state = 'active';

-- 7. send_batch table
CREATE TABLE IF NOT EXISTS send_batch (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz NULL,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'stopped_quota', 'failed')),
    recipient_count integer NOT NULL DEFAULT 0,
    note text NULL
);

-- 8. send_record table
CREATE TABLE IF NOT EXISTS send_record (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id uuid NOT NULL REFERENCES send_batch(id),
    voter_id uuid NOT NULL REFERENCES voter(id),
    code_id uuid NOT NULL, -- Historical reference, NO foreign key to voting_code
    email text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'bounced')),
    sent_at timestamptz NULL,
    failure_note text NULL
);

-- 9. selection table (BALLOTS - Principle I, II, IV)
-- Deliberately NO voter_id, NO session_id, NO timestamp, and NO foreign key to choice.
CREATE TABLE IF NOT EXISTS selection (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    election_id uuid NOT NULL REFERENCES election(id),
    position_id uuid NOT NULL REFERENCES position(id),
    choice_id uuid NOT NULL -- NO foreign key to choice
);

CREATE INDEX IF NOT EXISTS selection_tally_idx
    ON selection(election_id, position_id, choice_id);

-- 10. admin_session table
CREATE TABLE IF NOT EXISTS admin_session (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor text NOT NULL DEFAULT 'chairman',
    token_hash bytea NOT NULL UNIQUE,
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'ended')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    step_up_at timestamptz NULL,
    ended_at timestamptz NULL
);

-- 11. admin_action table (Audit log - append only)
CREATE TABLE IF NOT EXISTS admin_action (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor text NOT NULL,
    action text NOT NULL,
    subject_id uuid NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 12. security_event table (Security audit log - append only)
CREATE TABLE IF NOT EXISTS security_event (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    event_type text NOT NULL,
    voter_id uuid NULL,
    code_id uuid NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 13. tally_snapshot table (Permanent certified results)
CREATE TABLE IF NOT EXISTS tally_snapshot (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    election_id uuid NOT NULL REFERENCES election(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    certified_by text NOT NULL
);

-- 14. reconciliation_snapshot table (Permanent certified reconciliation)
CREATE TABLE IF NOT EXISTS reconciliation_snapshot (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    election_id uuid NOT NULL REFERENCES election(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    certified_by text NOT NULL
);

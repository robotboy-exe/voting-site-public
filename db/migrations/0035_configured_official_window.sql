-- db/migrations/0035_configured_official_window.sql
-- T175: configured official voting window.
-- The database owner configures the official start, duration and automatic-close
-- grace while the election is in draft. Every change is audit-logged. Opening
-- freezes the values, and application-role scheduling/opening must exactly match
-- the configured official window. The authenticated pre-T extension rule is
-- unchanged. Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Official window columns and defaults (Nov 9, 2026, 09:00-17:00 Africa/Lagos,
--    automatic close at 17:20). Existing rows are aligned to their current values.
--------------------------------------------------------------------------------

ALTER TABLE election
    ADD COLUMN IF NOT EXISTS official_opens_at timestamptz NOT NULL
        DEFAULT '2026-11-09 09:00:00+01'::timestamptz,
    ADD COLUMN IF NOT EXISTS official_window_minutes integer NOT NULL
        DEFAULT 480 CHECK (official_window_minutes > 0),
    ADD COLUMN IF NOT EXISTS official_grace_minutes integer NOT NULL
        DEFAULT 20 CHECK (official_grace_minutes >= 0);

UPDATE election
SET official_opens_at = scheduled_opens_at,
    official_window_minutes = window_minutes,
    official_grace_minutes = grace_minutes;

--------------------------------------------------------------------------------
-- 2. Owner-only configuration function
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION owner_configure_official_window(
    p_opens_at timestamptz,
    p_window_minutes integer,
    p_grace_minutes integer
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_closes_at timestamptz;
    v_automatic_close_at timestamptz;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status <> 'draft' THEN
        RETURN jsonb_build_object('status', 'not_draft');
    END IF;

    IF p_opens_at IS NULL
       OR p_window_minutes IS NULL
       OR p_window_minutes <= 0
       OR p_grace_minutes IS NULL
       OR p_grace_minutes < 0 THEN
        RETURN jsonb_build_object('status', 'invalid_official_window');
    END IF;

    v_closes_at := p_opens_at + (p_window_minutes || ' minutes')::interval;
    v_automatic_close_at :=
        v_closes_at + (p_grace_minutes || ' minutes')::interval;

    PERFORM set_config('voting.official_window_write', 'active', true);

    UPDATE election
    SET official_opens_at = p_opens_at,
        official_window_minutes = p_window_minutes,
        official_grace_minutes = p_grace_minutes,
        scheduled_opens_at = p_opens_at,
        window_minutes = p_window_minutes,
        grace_minutes = p_grace_minutes
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'owner',
        'configure_official_window',
        jsonb_build_object(
            'old', jsonb_build_object(
                'official_opens_at', v_election.official_opens_at,
                'official_window_minutes', v_election.official_window_minutes,
                'official_grace_minutes', v_election.official_grace_minutes
            ),
            'new', jsonb_build_object(
                'official_opens_at', p_opens_at,
                'official_window_minutes', p_window_minutes,
                'official_grace_minutes', p_grace_minutes,
                'closes_at', v_closes_at,
                'automatic_close_at', v_automatic_close_at
            )
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'official_opens_at', p_opens_at,
        'official_window_minutes', p_window_minutes,
        'official_grace_minutes', p_grace_minutes,
        'closes_at', v_closes_at,
        'automatic_close_at', v_automatic_close_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION owner_configure_official_window(timestamptz, integer, integer) FROM PUBLIC;

--------------------------------------------------------------------------------
-- 3. Application-role schedule must match the configured official window
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_set_schedule(
    p_admin_session_hash bytea,
    p_scheduled_opens_at timestamptz,
    p_window_minutes integer
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_now timestamptz := clock_timestamp();
    v_scheduled_closes_at timestamptz;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' THEN
        RETURN jsonb_build_object('status', 'not_draft');
    END IF;

    IF p_scheduled_opens_at IS NULL
       OR p_scheduled_opens_at <= v_now
       OR p_window_minutes IS NULL
       OR p_window_minutes <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_schedule');
    END IF;

    IF p_scheduled_opens_at IS DISTINCT FROM v_election.official_opens_at
       OR p_window_minutes IS DISTINCT FROM v_election.official_window_minutes THEN
        RETURN jsonb_build_object(
            'status', 'official_window_mismatch',
            'official_opens_at', v_election.official_opens_at,
            'official_window_minutes', v_election.official_window_minutes,
            'official_grace_minutes', v_election.official_grace_minutes
        );
    END IF;

    v_scheduled_closes_at :=
        v_election.official_opens_at +
        (v_election.official_window_minutes || ' minutes')::interval;

    UPDATE election
    SET scheduled_opens_at = v_election.official_opens_at,
        window_minutes = v_election.official_window_minutes
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'schedule',
        jsonb_build_object(
            'old', jsonb_build_object(
                'scheduled_opens_at', v_election.scheduled_opens_at,
                'window_minutes', v_election.window_minutes
            ),
            'new', jsonb_build_object(
                'scheduled_opens_at', v_election.official_opens_at,
                'window_minutes', v_election.official_window_minutes
            )
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'scheduled_opens_at', v_election.official_opens_at,
        'window_minutes', v_election.official_window_minutes,
        'scheduled_closes_at', v_scheduled_closes_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) TO admin_app;

--------------------------------------------------------------------------------
-- 4. Opening accepts only the configured official window
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_open_election(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_now timestamptz := clock_timestamp();
    v_closes_at timestamptz;
    v_validation text;
    v_computed_ballot_hash text;
    v_ballot_hash text;
    v_voted_count integer;
    v_ballot_row_count integer;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' THEN
        RETURN jsonb_build_object('status', 'not_draft');
    END IF;

    IF v_election.scheduled_opens_at IS DISTINCT FROM v_election.official_opens_at
       OR v_election.window_minutes IS DISTINCT FROM v_election.official_window_minutes
       OR v_election.grace_minutes IS DISTINCT FROM v_election.official_grace_minutes THEN
        RETURN jsonb_build_object(
            'status', 'official_window_mismatch',
            'official_opens_at', v_election.official_opens_at,
            'official_window_minutes', v_election.official_window_minutes,
            'official_grace_minutes', v_election.official_grace_minutes
        );
    END IF;

    -- Roster freeze gate: the count and hash must be present and canonical.
    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;
    IF v_election.initial_voter_count IS NULL
       OR v_election.initial_voter_count <= 0
       OR v_election.roster_hash IS NULL
       OR v_election.roster_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('status', 'invalid_roster_hash');
    END IF;

    -- The announced opening time must have been reached.
    IF v_now < v_election.scheduled_opens_at THEN
        RETURN jsonb_build_object('status', 'not_open_yet');
    END IF;

    -- An election opens with a zero report: no voter may already be marked and
    -- no ballot row may exist.
    SELECT count(*)::integer INTO v_voted_count
    FROM voter WHERE has_voted = true;
    SELECT count(*)::integer INTO v_ballot_row_count
    FROM selection WHERE election_id = v_election.id;
    IF v_voted_count <> 0 OR v_ballot_row_count <> 0 THEN
        RETURN jsonb_build_object('status', 'invalid_state');
    END IF;

    -- Lock positions then choices in canonical order before validating or
    -- recomputing the ballot hash.
    PERFORM id
    FROM position
    WHERE election_id = v_election.id
    ORDER BY display_order, id
    FOR UPDATE;

    PERFORM c.id
    FROM choice c
    JOIN position p ON p.id = c.position_id
    WHERE p.election_id = v_election.id
    ORDER BY p.display_order, p.id, c.display_order, c.id
    FOR UPDATE OF c;

    IF v_election.ballot_frozen IS NOT TRUE THEN
        v_validation := internal_ballot_validation(v_election.id);
        IF v_validation <> 'ok' THEN
            RETURN jsonb_build_object('status', v_validation);
        END IF;

        v_computed_ballot_hash := internal_ballot_hash(v_election.id);
        v_ballot_hash := v_computed_ballot_hash;
    ELSE
        IF v_election.ballot_hash IS NULL
           OR v_election.ballot_hash !~ '^[0-9a-f]{64}$' THEN
            RETURN jsonb_build_object('status', 'invalid_ballot_hash');
        END IF;

        v_computed_ballot_hash := internal_ballot_hash(v_election.id);
        IF v_computed_ballot_hash IS DISTINCT FROM v_election.ballot_hash THEN
            RETURN jsonb_build_object('status', 'ballot_hash_mismatch');
        END IF;
        v_ballot_hash := v_election.ballot_hash;
    END IF;

    v_closes_at :=
        v_election.scheduled_opens_at +
        (v_election.window_minutes || ' minutes')::interval;

    UPDATE election
    SET status = 'open',
        ballot_frozen = true,
        ballot_hash = v_ballot_hash,
        frozen_ballot_at = COALESCE(v_election.frozen_ballot_at, v_now),
        opens_at = v_now,
        closes_at = v_closes_at,
        published_closes_at = v_closes_at,
        published_window_minutes = v_election.window_minutes,
        published_at = v_now
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'open',
        jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'opens_at', v_now,
            'closes_at', v_closes_at,
            'window_minutes', v_election.window_minutes,
            'official_opens_at', v_election.official_opens_at,
            'official_window_minutes', v_election.official_window_minutes,
            'official_grace_minutes', v_election.official_grace_minutes,
            'voted', 0,
            'ballot_rows', 0
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'opens_at', v_now,
        'closes_at', v_closes_at,
        'hashes', jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash
        )
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_open_election(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 5. Settings no longer accept the official grace (owner-managed)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_set_settings(p_admin_session_hash bytea, p_settings jsonb)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_key text;
    v_allowed text[] := ARRAY[
        'session_minutes',
        'max_wrong_attempts',
        'cooldown_minutes',
        'helpdesk_code_minutes',
        'admin_idle_minutes',
        'step_up_minutes',
        'dispute_window_days',
        'daily_send_cap',
        'turnout_audience',
        'results_audience'
    ];
    v_session_minutes integer;
    v_grace_minutes integer;
    v_max_wrong_attempts integer;
    v_cooldown_minutes integer;
    v_helpdesk_code_minutes integer;
    v_admin_idle_minutes integer;
    v_step_up_minutes integer;
    v_dispute_window_days integer;
    v_daily_send_cap integer;
    v_turnout_audience text;
    v_results_audience text;
    v_old jsonb;
    v_new jsonb;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' THEN
        RETURN jsonb_build_object('status', 'not_draft');
    END IF;

    IF p_settings IS NULL OR jsonb_typeof(p_settings) <> 'object' THEN
        RETURN jsonb_build_object('status', 'invalid_settings');
    END IF;

    FOR v_key IN SELECT jsonb_object_keys(p_settings) LOOP
        IF NOT (v_key = ANY(v_allowed)) THEN
            RETURN jsonb_build_object('status', 'invalid_settings');
        END IF;

        IF v_key IN ('turnout_audience', 'results_audience') THEN
            IF jsonb_typeof(p_settings->v_key) <> 'string' THEN
                RETURN jsonb_build_object('status', 'invalid_settings');
            END IF;
        ELSE
            IF jsonb_typeof(p_settings->v_key) <> 'number'
               OR (p_settings->>v_key) !~ '^[0-9]+$' THEN
                RETURN jsonb_build_object('status', 'invalid_settings');
            END IF;
        END IF;
    END LOOP;

    v_session_minutes := CASE WHEN p_settings ? 'session_minutes'
        THEN (p_settings->>'session_minutes')::integer ELSE v_election.session_minutes END;
    v_grace_minutes := v_election.grace_minutes;
    v_max_wrong_attempts := CASE WHEN p_settings ? 'max_wrong_attempts'
        THEN (p_settings->>'max_wrong_attempts')::integer ELSE v_election.max_wrong_attempts END;
    v_cooldown_minutes := CASE WHEN p_settings ? 'cooldown_minutes'
        THEN (p_settings->>'cooldown_minutes')::integer ELSE v_election.cooldown_minutes END;
    v_helpdesk_code_minutes := CASE WHEN p_settings ? 'helpdesk_code_minutes'
        THEN (p_settings->>'helpdesk_code_minutes')::integer ELSE v_election.helpdesk_code_minutes END;
    v_admin_idle_minutes := CASE WHEN p_settings ? 'admin_idle_minutes'
        THEN (p_settings->>'admin_idle_minutes')::integer ELSE v_election.admin_idle_minutes END;
    v_step_up_minutes := CASE WHEN p_settings ? 'step_up_minutes'
        THEN (p_settings->>'step_up_minutes')::integer ELSE v_election.step_up_minutes END;
    v_dispute_window_days := CASE WHEN p_settings ? 'dispute_window_days'
        THEN (p_settings->>'dispute_window_days')::integer ELSE v_election.dispute_window_days END;
    v_daily_send_cap := CASE WHEN p_settings ? 'daily_send_cap'
        THEN (p_settings->>'daily_send_cap')::integer ELSE v_election.daily_send_cap END;

    v_turnout_audience := CASE WHEN p_settings ? 'turnout_audience'
        THEN (p_settings->>'turnout_audience') ELSE v_election.turnout_audience END;
    v_results_audience := CASE WHEN p_settings ? 'results_audience'
        THEN (p_settings->>'results_audience') ELSE v_election.results_audience END;

    IF v_session_minutes <= 0
       OR v_grace_minutes < 0
       OR v_max_wrong_attempts <= 0
       OR v_cooldown_minutes <= 0
       OR v_helpdesk_code_minutes <= 0
       OR v_admin_idle_minutes <= 0
       OR v_step_up_minutes <= 0
       OR v_dispute_window_days <= 0
       OR v_daily_send_cap < 1
       OR v_daily_send_cap > 300
       OR v_turnout_audience NOT IN ('logged_in_voters', 'public')
       OR v_results_audience NOT IN ('voters_and_observers', 'observers_only') THEN
        RETURN jsonb_build_object('status', 'invalid_settings');
    END IF;

    v_old := jsonb_build_object(
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.grace_minutes,
        'max_wrong_attempts', v_election.max_wrong_attempts,
        'cooldown_minutes', v_election.cooldown_minutes,
        'helpdesk_code_minutes', v_election.helpdesk_code_minutes,
        'admin_idle_minutes', v_election.admin_idle_minutes,
        'step_up_minutes', v_election.step_up_minutes,
        'dispute_window_days', v_election.dispute_window_days,
        'daily_send_cap', v_election.daily_send_cap,
        'turnout_audience', v_election.turnout_audience,
        'results_audience', v_election.results_audience
    );

    v_new := jsonb_build_object(
        'session_minutes', v_session_minutes,
        'grace_minutes', v_grace_minutes,
        'max_wrong_attempts', v_max_wrong_attempts,
        'cooldown_minutes', v_cooldown_minutes,
        'helpdesk_code_minutes', v_helpdesk_code_minutes,
        'admin_idle_minutes', v_admin_idle_minutes,
        'step_up_minutes', v_step_up_minutes,
        'dispute_window_days', v_dispute_window_days,
        'daily_send_cap', v_daily_send_cap,
        'turnout_audience', v_turnout_audience,
        'results_audience', v_results_audience
    );

    UPDATE election
    SET session_minutes = v_session_minutes,
        grace_minutes = v_grace_minutes,
        max_wrong_attempts = v_max_wrong_attempts,
        cooldown_minutes = v_cooldown_minutes,
        helpdesk_code_minutes = v_helpdesk_code_minutes,
        admin_idle_minutes = v_admin_idle_minutes,
        step_up_minutes = v_step_up_minutes,
        dispute_window_days = v_dispute_window_days,
        daily_send_cap = v_daily_send_cap,
        turnout_audience = v_turnout_audience,
        results_audience = v_results_audience
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'settings',
        jsonb_build_object('old', v_old, 'new', v_new)
    );

    RETURN jsonb_build_object('status', 'ok', 'settings', v_new);
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_set_settings(bytea, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_set_settings(bytea, jsonb) TO admin_app;

--------------------------------------------------------------------------------
-- 6. Election state trigger: official window is owner-configured and frozen
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_election_state_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_setting_write text;
BEGIN
    -- Only allow transitions: draft -> open -> closed
    IF OLD.status = 'draft' AND NEW.status NOT IN ('draft', 'open') THEN
        RAISE EXCEPTION 'Invalid election status transition from draft to %', NEW.status;
    ELSIF OLD.status = 'open' AND NEW.status NOT IN ('open', 'closed') THEN
        RAISE EXCEPTION 'Invalid election status transition from open to %', NEW.status;
    ELSIF OLD.status = 'closed' AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'Closed election cannot transition back to %', NEW.status;
    END IF;

    -- While draft, only the owner configuration function may change the official window.
    IF OLD.status = 'draft' AND (
        NEW.official_opens_at IS DISTINCT FROM OLD.official_opens_at OR
        NEW.official_window_minutes IS DISTINCT FROM OLD.official_window_minutes OR
        NEW.official_grace_minutes IS DISTINCT FROM OLD.official_grace_minutes
    ) AND COALESCE(current_setting('voting.official_window_write', true), '') <> 'active' THEN
        RAISE EXCEPTION 'official window can only be configured via owner_configure_official_window';
    END IF;

    -- The database opening gate: a direct draft -> open update must satisfy
    -- every condition the canonical function enforces.
    IF OLD.status = 'draft' AND NEW.status = 'open' THEN
        IF NEW.roster_frozen IS NOT TRUE THEN
            RAISE EXCEPTION 'Election cannot open without a frozen roster';
        END IF;
        IF NEW.initial_voter_count IS NULL OR NEW.initial_voter_count <= 0 THEN
            RAISE EXCEPTION 'Election cannot open without an immutable initial voter count';
        END IF;
        IF NEW.roster_hash IS NULL OR NEW.roster_hash !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION 'Election cannot open without a canonical roster hash';
        END IF;
        IF NEW.ballot_frozen IS NOT TRUE THEN
            RAISE EXCEPTION 'Election cannot open without a frozen ballot';
        END IF;
        IF NEW.ballot_hash IS NULL OR NEW.ballot_hash !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION 'Election cannot open without a canonical ballot hash';
        END IF;
        IF NEW.frozen_ballot_at IS NULL THEN
            RAISE EXCEPTION 'Election cannot open without a ballot freeze timestamp';
        END IF;
        IF NEW.opens_at IS NULL OR NEW.closes_at IS NULL OR NEW.published_at IS NULL
           OR NEW.published_closes_at IS NULL OR NEW.published_window_minutes IS NULL THEN
            RAISE EXCEPTION 'Election cannot open without published opening time and window';
        END IF;
        IF NEW.scheduled_opens_at > clock_timestamp() THEN
            RAISE EXCEPTION 'Election cannot open before the announced opening time';
        END IF;
        IF NEW.scheduled_opens_at IS DISTINCT FROM NEW.official_opens_at
           OR NEW.window_minutes IS DISTINCT FROM NEW.official_window_minutes
           OR NEW.grace_minutes IS DISTINCT FROM NEW.official_grace_minutes THEN
            RAISE EXCEPTION 'Election cannot open outside the configured official window';
        END IF;
        IF internal_roster_hash() IS DISTINCT FROM NEW.roster_hash THEN
            RAISE EXCEPTION 'Election cannot open with a roster hash that does not match the frozen roster';
        END IF;
        IF internal_ballot_hash(NEW.id) IS DISTINCT FROM NEW.ballot_hash THEN
            RAISE EXCEPTION 'Election cannot open with a ballot hash that does not match the frozen ballot';
        END IF;
        IF EXISTS (SELECT 1 FROM voter WHERE has_voted = true)
           OR EXISTS (SELECT 1 FROM selection WHERE election_id = NEW.id) THEN
            RAISE EXCEPTION 'Election cannot open with an existing vote or ballot row';
        END IF;
    END IF;

    -- Freezes are one-way.
    IF OLD.roster_frozen = true AND NEW.roster_frozen = false THEN
        RAISE EXCEPTION 'election.roster_frozen cannot be cleared';
    END IF;
    IF OLD.ballot_frozen = true AND NEW.ballot_frozen = false THEN
        RAISE EXCEPTION 'election.ballot_frozen cannot be cleared';
    END IF;

    -- Frozen hashes, timestamps and the initial count are immutable once set.
    IF OLD.roster_hash IS NOT NULL AND NEW.roster_hash IS DISTINCT FROM OLD.roster_hash THEN
        RAISE EXCEPTION 'election.roster_hash is immutable once set';
    END IF;
    IF OLD.ballot_hash IS NOT NULL AND NEW.ballot_hash IS DISTINCT FROM OLD.ballot_hash THEN
        RAISE EXCEPTION 'election.ballot_hash is immutable once set';
    END IF;
    IF OLD.roster_additions_hash IS NOT NULL AND
       NEW.roster_additions_hash IS DISTINCT FROM OLD.roster_additions_hash THEN
        RAISE EXCEPTION 'election.roster_additions_hash is immutable once set';
    END IF;
    IF OLD.frozen_at IS NOT NULL AND NEW.frozen_at IS DISTINCT FROM OLD.frozen_at THEN
        RAISE EXCEPTION 'election.frozen_at is immutable once set';
    END IF;
    IF OLD.frozen_ballot_at IS NOT NULL AND
       NEW.frozen_ballot_at IS DISTINCT FROM OLD.frozen_ballot_at THEN
        RAISE EXCEPTION 'election.frozen_ballot_at is immutable once set';
    END IF;
    IF OLD.initial_voter_count IS NOT NULL AND
       NEW.initial_voter_count IS DISTINCT FROM OLD.initial_voter_count THEN
        RAISE EXCEPTION 'election.initial_voter_count is immutable once set';
    END IF;
    IF OLD.opens_at IS NOT NULL AND NEW.opens_at IS DISTINCT FROM OLD.opens_at THEN
        RAISE EXCEPTION 'election.opens_at is immutable once set';
    END IF;
    IF OLD.closed_at IS NOT NULL AND NEW.closed_at IS DISTINCT FROM OLD.closed_at THEN
        RAISE EXCEPTION 'election.closed_at is immutable once set';
    END IF;
    IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
        RAISE EXCEPTION 'election.published_at is immutable once set';
    END IF;

    -- The additions hash exists only for a closed election.
    IF NEW.roster_additions_hash IS NOT NULL AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'election.roster_additions_hash can only be set by close';
    END IF;

    -- After roster freeze, voter_count can only move by +1 through the
    -- transaction-local admin_add_voter flag. It never decreases or resets.
    IF OLD.roster_frozen = true AND NEW.voter_count IS DISTINCT FROM OLD.voter_count THEN
        IF NEW.voter_count IS NULL OR NEW.voter_count <> OLD.voter_count + 1 THEN
            RAISE EXCEPTION 'election.voter_count may only increase by exactly one after roster freeze';
        END IF;
        IF current_setting('voting.voter_addition', true) IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'election.voter_count can only change through admin_add_voter';
        END IF;
    END IF;

    -- Settings protection when not in draft.
    IF OLD.status <> 'draft' THEN
        v_setting_write := COALESCE(current_setting('voting.setting_write', true), '');

        IF OLD.session_minutes <> NEW.session_minutes OR
           OLD.grace_minutes <> NEW.grace_minutes OR
           OLD.max_wrong_attempts <> NEW.max_wrong_attempts OR
           OLD.cooldown_minutes <> NEW.cooldown_minutes OR
           OLD.helpdesk_code_minutes <> NEW.helpdesk_code_minutes OR
           OLD.admin_idle_minutes <> NEW.admin_idle_minutes OR
           OLD.step_up_minutes <> NEW.step_up_minutes OR
           OLD.dispute_window_days <> NEW.dispute_window_days OR
           OLD.scheduled_opens_at <> NEW.scheduled_opens_at OR
           OLD.official_opens_at IS DISTINCT FROM NEW.official_opens_at OR
           OLD.official_window_minutes IS DISTINCT FROM NEW.official_window_minutes OR
           OLD.official_grace_minutes IS DISTINCT FROM NEW.official_grace_minutes OR
           OLD.turnout_audience IS DISTINCT FROM NEW.turnout_audience OR
           OLD.results_audience IS DISTINCT FROM NEW.results_audience THEN
            RAISE EXCEPTION 'Election settings cannot be modified after leaving draft';
        END IF;

        IF OLD.daily_send_cap <> NEW.daily_send_cap THEN
            IF v_setting_write <> 'cap' THEN
                RAISE EXCEPTION 'daily_send_cap can only be modified via admin_reset_daily_cap';
            END IF;
        END IF;

        IF (OLD.closes_at IS DISTINCT FROM NEW.closes_at OR
            OLD.window_minutes <> NEW.window_minutes OR
            OLD.published_closes_at IS DISTINCT FROM NEW.published_closes_at OR
            OLD.published_window_minutes IS DISTINCT FROM NEW.published_window_minutes) AND
           NEW.status = OLD.status THEN
            IF v_setting_write <> 'extend' THEN
                RAISE EXCEPTION 'closes_at and window_minutes can only be modified via admin_extend_election';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

REVOKE EXECUTE ON FUNCTION trg_election_state_guard() FROM PUBLIC;

--------------------------------------------------------------------------------
-- 7. Expose the configured official window to admin/public reads
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION public_election_info()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_info jsonb;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_info := jsonb_build_object(
        'name', v_election.name,
        'status', v_election.status,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'opens_at', v_election.opens_at,
        'window_minutes', v_election.window_minutes,
        'grace_minutes', v_election.grace_minutes,
        'official_opens_at', v_election.official_opens_at,
        'official_window_minutes', v_election.official_window_minutes,
        'official_grace_minutes', v_election.official_grace_minutes,
        'official_closes_at',
            v_election.official_opens_at +
            (v_election.official_window_minutes || ' minutes')::interval,
        'automatic_close_at',
            v_election.official_opens_at +
            ((v_election.official_window_minutes + v_election.official_grace_minutes) || ' minutes')::interval,
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen,
        'server_time', clock_timestamp()
    );

    IF v_election.roster_frozen = true THEN
        v_info := v_info || jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'post_freeze_additions_count', COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
        );
    END IF;

    IF v_election.status IN ('open', 'closed') THEN
        v_info := v_info || jsonb_build_object(
            'closes_at', v_election.closes_at,
            'published_closes_at', v_election.published_closes_at,
            'published_window_minutes', v_election.published_window_minutes,
            'published_at', v_election.published_at,
            'ballot_hash', v_election.ballot_hash
        );
    END IF;

    IF v_election.status = 'closed' THEN
        v_info := v_info || jsonb_build_object(
            'roster_additions_hash', v_election.roster_additions_hash
        );
    END IF;

    RETURN v_info;
END;
$$;

REVOKE EXECUTE ON FUNCTION public_election_info() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app, admin_app, reporting;

CREATE OR REPLACE FUNCTION admin_status(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_turnout jsonb;
    v_quota jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_turnout := internal_turnout();
    v_quota := sender_quota_status();

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_status', v_election.status,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'window_minutes', v_election.window_minutes,
        'grace_minutes', v_election.grace_minutes,
        'official_opens_at', v_election.official_opens_at,
        'official_window_minutes', v_election.official_window_minutes,
        'official_grace_minutes', v_election.official_grace_minutes,
        'official_closes_at',
            v_election.official_opens_at +
            (v_election.official_window_minutes || ' minutes')::interval,
        'automatic_close_at',
            v_election.official_opens_at +
            ((v_election.official_window_minutes + v_election.official_grace_minutes) || ' minutes')::interval,
        'published_closes_at', v_election.published_closes_at,
        'published_window_minutes', v_election.published_window_minutes,
        'initial_voter_count', v_election.initial_voter_count,
        'voter_count', v_election.voter_count,
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
            ELSE 0
        END,
        'roster_frozen', v_election.roster_frozen,
        'roster_hash', v_election.roster_hash,
        'ballot_frozen', v_election.ballot_frozen,
        'ballot_hash', v_election.ballot_hash,
        'roster_additions_hash', v_election.roster_additions_hash,
        'sent_last_24h', (v_quota->>'sent_last_24h')::integer,
        'cap', (v_quota->>'cap')::integer,
        'remaining', (v_quota->>'remaining')::integer,
        'window_resets_at', v_quota->'window_resets_at',
        'server_time', clock_timestamp()
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_status(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_status(bytea) TO admin_app;

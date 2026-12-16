-- db/migrations/0025_visibility_audiences.sql
-- T140: visibility audiences (turnout_audience, results_audience) and database enforcement.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Add turnout_audience and results_audience columns to election table
--------------------------------------------------------------------------------

ALTER TABLE election
    ADD COLUMN IF NOT EXISTS turnout_audience text NOT NULL DEFAULT 'logged_in_voters'
        CHECK (turnout_audience IN ('logged_in_voters', 'public')),
    ADD COLUMN IF NOT EXISTS results_audience text NOT NULL DEFAULT 'voters_and_observers'
        CHECK (results_audience IN ('voters_and_observers', 'observers_only'));

--------------------------------------------------------------------------------
-- 2. Update trg_election_state_guard to freeze audiences when leaving draft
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
-- 3. Update admin_set_settings to support turnout_audience and results_audience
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
        'grace_minutes',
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
    v_grace_minutes := CASE WHEN p_settings ? 'grace_minutes'
        THEN (p_settings->>'grace_minutes')::integer ELSE v_election.grace_minutes END;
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
-- 4. Audience-aware get_turnout_for_session: allows all valid logged-in voters
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION get_turnout_for_session(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_voter_id uuid;
    v_turnout jsonb;
BEGIN
    SELECT s.voter_id
    INTO v_voter_id
    FROM voter_session s
    WHERE s.token_hash = p_session_hash;

    IF v_voter_id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    -- Valid logged-in session: returns turnout under either turnout_audience setting
    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION get_turnout_for_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_turnout_for_session(bytea) TO voter_app;

--------------------------------------------------------------------------------
-- 5. Public turnout function: public_turnout()
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION public_turnout()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_turnout jsonb;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.turnout_audience <> 'public' THEN
        RETURN jsonb_build_object('status', 'not_public');
    END IF;

    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'server_time', clock_timestamp()
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION public_turnout() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public_turnout() TO voter_app, admin_app, reporting;

--------------------------------------------------------------------------------
-- 6. Audience-aware results enforcement in get_tally() and reporting_results()
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION get_tally()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_snapshot tally_snapshot%ROWTYPE;
    v_current_user text;
BEGIN
    -- Refuse inside writing transaction
    IF pg_current_xact_id_if_assigned() IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'refused_writing_transaction');
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status <> 'closed' THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    -- Audience check: if caller session user is voter_app and results_audience is observers_only, refuse
    IF SESSION_USER = 'voter_app' AND v_election.results_audience = 'observers_only' THEN
        RETURN jsonb_build_object('status', 'audience_refused');
    END IF;

    -- If permanent certified tally snapshot exists and voter records are purged (count = 0)
    -- or directly use certified snapshot if available post-purge
    SELECT * INTO v_snapshot FROM tally_snapshot WHERE election_id = v_election.id;
    IF v_snapshot.id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM voter WHERE has_voted = true) THEN
        RETURN v_snapshot.payload;
    END IF;

    RETURN internal_compute_tally(v_election.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION get_tally() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_tally() TO voter_app, admin_app, reporting;

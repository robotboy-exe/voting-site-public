-- T203: remove voter/public voting-period counts while preserving admin turnout
-- and roster-freeze verification counts.

--------------------------------------------------------------------------------
-- 1. Completed voting sessions receive a count-free confirmation.
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_confirmation(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_state text;
BEGIN
    SELECT state INTO v_state
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_state IS NULL OR v_state <> 'complete' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    RETURN jsonb_build_object('status', 'ok');
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_confirmation(bytea) FROM PUBLIC, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION voter_confirmation(bytea) TO voter_app;

--------------------------------------------------------------------------------
-- 2. Former voter/public turnout functions remain dormant without app grants.
--------------------------------------------------------------------------------

REVOKE EXECUTE ON FUNCTION get_turnout_for_session(bytea)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE EXECUTE ON FUNCTION public_turnout()
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

-- The chairman's authenticated turnout function remains active and exclusive.
REVOKE EXECUTE ON FUNCTION admin_turnout(bytea)
    FROM PUBLIC, voter_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_turnout(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 3. turnout_audience remains stored but has no active mutation path.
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

        IF v_key = 'results_audience' THEN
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
-- 4. Public election information retains only roster-verification counts.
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

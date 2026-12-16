-- db/migrations/0010_settings_functions.sql
-- T076: canonical draft-only election settings function.
-- Created by schema_owner.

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
        'daily_send_cap'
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
        IF jsonb_typeof(p_settings->v_key) <> 'number'
           OR (p_settings->>v_key) !~ '^[0-9]+$' THEN
            RETURN jsonb_build_object('status', 'invalid_settings');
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

    IF v_session_minutes <= 0
       OR v_grace_minutes < 0
       OR v_max_wrong_attempts <= 0
       OR v_cooldown_minutes <= 0
       OR v_helpdesk_code_minutes <= 0
       OR v_admin_idle_minutes <= 0
       OR v_step_up_minutes <= 0
       OR v_dispute_window_days <= 0
       OR v_daily_send_cap < 1
       OR v_daily_send_cap > 300 THEN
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
        'daily_send_cap', v_election.daily_send_cap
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
        'daily_send_cap', v_daily_send_cap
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
        daily_send_cap = v_daily_send_cap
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

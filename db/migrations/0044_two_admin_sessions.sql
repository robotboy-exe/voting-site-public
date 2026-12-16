-- T210: allow two concurrent sessions for the shared chairman credentials.

CREATE OR REPLACE FUNCTION admin_start_session(p_token_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_active_count integer;
    v_evicted_session_id uuid;
    v_session_id uuid;
    v_expires_at timestamptz;
    v_action_details jsonb;
    v_result jsonb;
BEGIN
    -- The singleton election row serializes concurrent session starts.
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    UPDATE admin_session
    SET state = 'ended', ended_at = v_now
    WHERE state = 'active'
      AND last_seen_at <
          v_now - (v_election.admin_idle_minutes || ' minutes')::interval;

    SELECT count(*)::integer INTO v_active_count
    FROM admin_session
    WHERE state = 'active';

    IF v_active_count >= 2 THEN
        SELECT id INTO v_evicted_session_id
        FROM admin_session
        WHERE state = 'active'
        ORDER BY created_at, id
        LIMIT 1
        FOR UPDATE;

        UPDATE admin_session
        SET state = 'ended', ended_at = v_now
        WHERE id = v_evicted_session_id;
    END IF;

    INSERT INTO admin_session (actor, token_hash, state, created_at, last_seen_at)
    VALUES ('chairman', p_token_hash, 'active', v_now, v_now)
    RETURNING id INTO v_session_id;

    v_expires_at := v_now + (v_election.admin_idle_minutes || ' minutes')::interval;
    v_action_details := jsonb_build_object('session_id', v_session_id);
    v_result := jsonb_build_object(
        'status', 'ok',
        'session_id', v_session_id,
        'expires_at', v_expires_at
    );

    IF v_evicted_session_id IS NOT NULL THEN
        v_action_details := v_action_details ||
            jsonb_build_object('evicted_session_id', v_evicted_session_id);
        v_result := v_result ||
            jsonb_build_object('evicted_session_id', v_evicted_session_id);
    END IF;

    INSERT INTO admin_action (actor, action, details)
    VALUES ('chairman', 'login', v_action_details);

    RETURN v_result;
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_start_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_start_session(bytea) TO admin_app;

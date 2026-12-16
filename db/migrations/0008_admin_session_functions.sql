-- db/migrations/0008_admin_session_functions.sql
-- T031: chairman admin session lifecycle and the shared session/step-up gate.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- Internal gate used by lifecycle functions after the caller has locked the
-- singleton election row FOR UPDATE. It locks the admin session second.
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION internal_admin_check(
    p_admin_session_hash bytea,
    p_require_step_up boolean
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_session admin_session%ROWTYPE;
    v_now timestamptz := clock_timestamp();
BEGIN
    IF p_admin_session_hash IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    SELECT * INTO v_session
    FROM admin_session
    WHERE token_hash = p_admin_session_hash
    FOR UPDATE;

    IF v_session.id IS NULL OR v_session.state <> 'active' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF v_session.last_seen_at <
       v_now - (v_election.admin_idle_minutes || ' minutes')::interval THEN
        UPDATE admin_session
        SET state = 'ended', ended_at = v_now
        WHERE id = v_session.id AND state = 'active';
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF p_require_step_up THEN
        IF v_session.step_up_at IS NULL OR
           v_session.step_up_at <
           v_now - (v_election.step_up_minutes || ' minutes')::interval THEN
            RETURN jsonb_build_object('status', 'step_up_required');
        END IF;
    END IF;

    RETURN jsonb_build_object('status', 'ok', 'session_id', v_session.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_admin_check(bytea, boolean) FROM PUBLIC;

--------------------------------------------------------------------------------
-- Public admin session functions
--------------------------------------------------------------------------------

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
    v_session_id uuid;
    v_expires_at timestamptz;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    -- A new login ends every prior active admin session.
    UPDATE admin_session
    SET state = 'ended', ended_at = v_now
    WHERE state = 'active';

    INSERT INTO admin_session (actor, token_hash, state, created_at, last_seen_at)
    VALUES ('chairman', p_token_hash, 'active', v_now, v_now)
    RETURNING id INTO v_session_id;

    v_expires_at := v_now + (v_election.admin_idle_minutes || ' minutes')::interval;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'login',
        jsonb_build_object('session_id', v_session_id)
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'session_id', v_session_id,
        'expires_at', v_expires_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_start_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_start_session(bytea) TO admin_app;


CREATE OR REPLACE FUNCTION admin_touch(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_session admin_session%ROWTYPE;
    v_now timestamptz := clock_timestamp();
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    SELECT * INTO v_session
    FROM admin_session
    WHERE token_hash = p_admin_session_hash
    FOR UPDATE;

    IF v_session.id IS NULL OR v_session.state <> 'active' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF v_session.last_seen_at <
       v_now - (v_election.admin_idle_minutes || ' minutes')::interval THEN
        UPDATE admin_session
        SET state = 'ended', ended_at = v_now
        WHERE id = v_session.id AND state = 'active';
        RETURN jsonb_build_object('status', 'stale');
    END IF;

    UPDATE admin_session
    SET last_seen_at = v_now
    WHERE id = v_session.id;

    RETURN jsonb_build_object('status', 'ok', 'last_seen_at', v_now);
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_touch(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_touch(bytea) TO admin_app;


CREATE OR REPLACE FUNCTION admin_step_up(p_admin_session_hash bytea)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_session admin_session%ROWTYPE;
    v_now timestamptz := clock_timestamp();
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN 'invalid_session';
    END IF;

    SELECT * INTO v_session
    FROM admin_session
    WHERE token_hash = p_admin_session_hash
    FOR UPDATE;

    IF v_session.id IS NULL OR v_session.state <> 'active' THEN
        RETURN 'invalid_session';
    END IF;

    IF v_session.last_seen_at <
       v_now - (v_election.admin_idle_minutes || ' minutes')::interval THEN
        UPDATE admin_session
        SET state = 'ended', ended_at = v_now
        WHERE id = v_session.id AND state = 'active';
        RETURN 'invalid_session';
    END IF;

    UPDATE admin_session
    SET step_up_at = v_now, last_seen_at = v_now
    WHERE id = v_session.id;

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_step_up(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_step_up(bytea) TO admin_app;


CREATE OR REPLACE FUNCTION admin_end_session(p_admin_session_hash bytea)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session_id uuid;
    v_now timestamptz := clock_timestamp();
BEGIN
    -- Lock election first for a consistent lifecycle lock order.
    PERFORM id FROM election LIMIT 1 FOR UPDATE;

    UPDATE admin_session
    SET state = 'ended', ended_at = v_now
    WHERE token_hash = p_admin_session_hash AND state = 'active'
    RETURNING id INTO v_session_id;

    IF v_session_id IS NOT NULL THEN
        INSERT INTO admin_action (actor, action, details)
        VALUES (
            'chairman',
            'logout',
            jsonb_build_object('session_id', v_session_id)
        );
    END IF;
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_end_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_end_session(bytea) TO admin_app;

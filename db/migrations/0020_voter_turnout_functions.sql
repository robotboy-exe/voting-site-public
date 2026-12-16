-- db/migrations/0020_voter_turnout_functions.sql
-- T056: get_turnout_for_session and voter_confirmation functions
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. get_turnout_for_session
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
    v_state text;
    v_has_voted boolean;
    v_turnout jsonb;
BEGIN
    SELECT s.voter_id, s.state, v.has_voted
    INTO v_voter_id, v_state, v_has_voted
    FROM voter_session s
    JOIN voter v ON v.id = s.voter_id
    WHERE s.token_hash = p_session_hash;

    IF v_voter_id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF v_state <> 'complete' AND v_has_voted IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'not_voted');
    END IF;

    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_turnout->'registered',
        'voted', v_turnout->'voted',
        'turnout_percent', v_turnout->'turnout_percent'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION get_turnout_for_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_turnout_for_session(bytea) TO voter_app;

--------------------------------------------------------------------------------
-- 2. voter_confirmation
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
    v_turnout jsonb;
BEGIN
    SELECT state INTO v_state
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_state IS NULL OR v_state <> 'complete' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_turnout->'registered',
        'voted', v_turnout->'voted',
        'turnout_percent', v_turnout->'turnout_percent'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_confirmation(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_confirmation(bytea) TO voter_app;

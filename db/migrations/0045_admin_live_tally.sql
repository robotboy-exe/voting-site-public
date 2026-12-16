-- T212: read-only live candidate totals for a valid admin session while open.

CREATE OR REPLACE FUNCTION admin_live_tally(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_session_valid boolean;
    v_tally jsonb;
BEGIN
    IF pg_current_xact_id_if_assigned() IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'refused_writing_transaction');
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM admin_session s
        WHERE s.token_hash = p_admin_session_hash
          AND s.state = 'active'
          AND s.last_seen_at >=
              v_now - (v_election.admin_idle_minutes || ' minutes')::interval
    ) INTO v_session_valid;

    IF NOT v_session_valid THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF v_election.status <> 'open' THEN
        RETURN jsonb_build_object('status', 'not_open');
    END IF;

    v_tally := internal_compute_tally(v_election.id);
    RETURN jsonb_build_object(
        'status', 'ok',
        'positions', COALESCE(v_tally->'positions', '[]'::jsonb)
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_live_tally(bytea) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION admin_live_tally(bytea) FROM voter_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_live_tally(bytea) TO admin_app;

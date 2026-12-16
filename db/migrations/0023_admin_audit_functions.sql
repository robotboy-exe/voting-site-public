-- db/migrations/0023_admin_audit_functions.sql
-- T133: Implement admin_request_send and audit logging for code sending initiation.
-- Created by schema_owner.

CREATE OR REPLACE FUNCTION admin_request_send(p_admin_session_hash bytea)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
BEGIN
    -- 1. Lock election row first
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN 'no_election';
    END IF;

    -- 2. Validate committed admin session with step-up required
    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check->>'status';
    END IF;

    -- 3. Refuse after close
    IF v_election.status = 'closed' THEN
        RETURN 'election_closed';
    END IF;

    -- 4. Record append-only admin_action 'send_requested'
    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'send_requested',
        jsonb_build_object(
            'requested_at', clock_timestamp(),
            'election_status', v_election.status
        )
    );

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_request_send(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_request_send(bytea) TO admin_app;

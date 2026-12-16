-- db/migrations/0007_voter_session_functions.sql
-- T026: voter_logout function voiding active voter sessions
-- Created by schema_owner.

CREATE OR REPLACE FUNCTION voter_logout(p_session_hash bytea)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    UPDATE voter_session
    SET state = 'void'
    WHERE token_hash = p_session_hash AND state = 'active';
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_logout(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_logout(bytea) TO voter_app;

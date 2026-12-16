-- db/migrations/0037_sender_schedule_read.sql
-- T190: Database-authoritative sender schedule access returning scheduled_opens_at and window_minutes

CREATE OR REPLACE FUNCTION sender_get_schedule()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'window_minutes', v_election.window_minutes
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_get_schedule() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_get_schedule() TO admin_app;

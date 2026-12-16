-- db/migrations/0022_retention_functions.sql
-- T059: purge_expired_codes and purge_identifying_data retention functions
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. purge_expired_codes()
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION purge_expired_codes()
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_deleted_count integer := 0;
BEGIN
    -- Refuse if session user is not schema_owner
    IF session_user <> 'schema_owner' THEN
        RAISE EXCEPTION 'purge_expired_codes may only be called by schema_owner';
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN 0;
    END IF;

    -- Runs only when the election is closed and at least 24 hours have elapsed
    IF v_election.status <> 'closed' OR v_election.closed_at IS NULL THEN
        RETURN 0;
    END IF;

    IF clock_timestamp() < v_election.closed_at + interval '24 hours' THEN
        RETURN 0;
    END IF;

    DELETE FROM voting_code;
    GET DIAGNOSTICS v_deleted_count = ROW_COUNT;

    RETURN v_deleted_count;
END;
$$;

REVOKE EXECUTE ON FUNCTION purge_expired_codes() FROM PUBLIC;

--------------------------------------------------------------------------------
-- 2. purge_identifying_data(p_election_id uuid)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION purge_identifying_data(p_election_id uuid)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_archive jsonb;
    v_dispute_interval interval;
    v_voter_deleted integer := 0;
    v_session_deleted integer := 0;
    v_code_deleted integer := 0;
    v_send_record_deleted integer := 0;
    v_send_batch_deleted integer := 0;
    v_selection_deleted integer := 0;
    v_addendum_deleted integer := 0;
    v_admin_action_deleted integer := 0;
    v_admin_session_deleted integer := 0;
    v_security_event_deleted integer := 0;
BEGIN
    -- 1. Refuse if session user is not schema_owner
    IF session_user <> 'schema_owner' THEN
        RAISE EXCEPTION 'purge_identifying_data may only be called by schema_owner';
    END IF;

    -- 2. Verify election exists and matches id
    SELECT * INTO v_election FROM election WHERE id = p_election_id FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    -- 3. Require closed status and closed_at
    IF v_election.status <> 'closed' OR v_election.closed_at IS NULL THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    -- 4. Require complete redacted certified snapshots
    v_archive := internal_get_permanent_archive(v_election.id);
    IF v_archive->>'status' <> 'complete' THEN
        RETURN jsonb_build_object('status', 'incomplete_snapshots');
    END IF;

    -- 5. Read election.dispute_window_days (NEVER a hardcoded constant)
    v_dispute_interval := (v_election.dispute_window_days || ' days')::interval;
    IF clock_timestamp() < v_election.closed_at + v_dispute_interval THEN
        RETURN jsonb_build_object('status', 'dispute_window_not_elapsed');
    END IF;

    -- 6. Set transaction-local setting to satisfy append-only / retention guards
    PERFORM set_config('voting.purge_identifying_data', 'active', true);

    -- 7. Safely delete identifying records in foreign-key respecting order
    -- voter_session -> references voter(id)
    DELETE FROM voter_session;
    GET DIAGNOSTICS v_session_deleted = ROW_COUNT;

    -- send_record -> references send_batch(id), voter(id)
    DELETE FROM send_record;
    GET DIAGNOSTICS v_send_record_deleted = ROW_COUNT;

    -- send_batch
    DELETE FROM send_batch;
    GET DIAGNOSTICS v_send_batch_deleted = ROW_COUNT;

    -- voting_code (does not FK to voter, but contains voter references)
    DELETE FROM voting_code;
    GET DIAGNOSTICS v_code_deleted = ROW_COUNT;

    -- reconciliation_addendum -> temporary identifying addendum
    DELETE FROM reconciliation_addendum WHERE election_id = v_election.id;
    GET DIAGNOSTICS v_addendum_deleted = ROW_COUNT;

    -- selection -> ballots
    DELETE FROM selection WHERE election_id = v_election.id;
    GET DIAGNOSTICS v_selection_deleted = ROW_COUNT;

    -- security_event -> logs voter_id/code_id
    DELETE FROM security_event;
    GET DIAGNOSTICS v_security_event_deleted = ROW_COUNT;

    -- admin_action -> audit logs containing voter/action details
    DELETE FROM admin_action;
    GET DIAGNOSTICS v_admin_action_deleted = ROW_COUNT;

    -- admin_session
    DELETE FROM admin_session;
    GET DIAGNOSTICS v_admin_session_deleted = ROW_COUNT;

    -- voter -> identifies individuals
    DELETE FROM voter;
    GET DIAGNOSTICS v_voter_deleted = ROW_COUNT;

    RETURN jsonb_build_object(
        'status', 'ok',
        'voter_deleted', v_voter_deleted,
        'voter_session_deleted', v_session_deleted,
        'voting_code_deleted', v_code_deleted,
        'send_record_deleted', v_send_record_deleted,
        'send_batch_deleted', v_send_batch_deleted,
        'selection_deleted', v_selection_deleted,
        'reconciliation_addendum_deleted', v_addendum_deleted,
        'admin_action_deleted', v_admin_action_deleted,
        'admin_session_deleted', v_admin_session_deleted,
        'security_event_deleted', v_security_event_deleted
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION purge_identifying_data(uuid) FROM PUBLIC;

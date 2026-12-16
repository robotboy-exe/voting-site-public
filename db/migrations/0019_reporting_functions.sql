-- db/migrations/0019_reporting_functions.sql
-- T047: reporting_turnout() and reporting_results() for reporting role
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. reporting_turnout()
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION reporting_turnout()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_turnout jsonb;
BEGIN
    v_turnout := internal_turnout();

    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'server_time', clock_timestamp()
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION reporting_turnout() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting_turnout() TO reporting;

--------------------------------------------------------------------------------
-- 2. reporting_results()
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION reporting_results()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_tally jsonb;
    v_recon jsonb;
BEGIN
    -- Refuse inside writing transaction
    IF pg_current_xact_id_if_assigned() IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'refused_writing_transaction');
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status <> 'closed' THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    v_tally := internal_compute_tally(v_election.id);
    v_recon := internal_compute_reconciliation(v_election.id);

    RETURN jsonb_build_object(
        'status', 'ok',
        'tally', v_tally,
        'reconciliation', v_recon
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION reporting_results() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reporting_results() TO reporting;

-- db/migrations/0021_results_archive.sql
-- T113: immutable permanent redacted results archive and post-purge reporting fallbacks
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Helper to retrieve permanent redacted archive payloads
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION internal_get_permanent_archive(p_election_id uuid)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_tally_payload jsonb;
    v_recon_payload jsonb;
BEGIN
    SELECT payload INTO v_tally_payload
    FROM tally_snapshot
    WHERE election_id = p_election_id;

    SELECT payload INTO v_recon_payload
    FROM reconciliation_snapshot
    WHERE election_id = p_election_id;

    IF v_tally_payload IS NULL OR v_recon_payload IS NULL THEN
        RETURN jsonb_build_object('status', 'incomplete');
    END IF;

    RETURN jsonb_build_object(
        'status', 'complete',
        'tally', v_tally_payload,
        'reconciliation', v_recon_payload
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_get_permanent_archive(uuid) FROM PUBLIC;

--------------------------------------------------------------------------------
-- 2. Update get_tally to fall back to permanent snapshot if selections/voters purged
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION get_tally()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_snapshot tally_snapshot%ROWTYPE;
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

    -- If permanent certified tally snapshot exists and voter records are purged (count = 0)
    -- or directly use certified snapshot if available post-purge
    SELECT * INTO v_snapshot FROM tally_snapshot WHERE election_id = v_election.id;
    IF v_snapshot.id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM voter WHERE has_voted = true) THEN
        RETURN v_snapshot.payload;
    END IF;

    RETURN internal_compute_tally(v_election.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION get_tally() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_tally() TO voter_app, admin_app, reporting;

--------------------------------------------------------------------------------
-- 3. Update get_reconciliation to fall back to permanent snapshot if purged
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION get_reconciliation()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_snapshot reconciliation_snapshot%ROWTYPE;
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

    -- If permanent certified snapshot exists and voter/code records are purged
    SELECT * INTO v_snapshot FROM reconciliation_snapshot WHERE election_id = v_election.id;
    IF v_snapshot.id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM voter WHERE has_voted = true) THEN
        RETURN v_snapshot.payload;
    END IF;

    RETURN internal_compute_reconciliation(v_election.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION get_reconciliation() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_reconciliation() TO admin_app, reporting;

--------------------------------------------------------------------------------
-- 4. Update reporting_results to fall back to permanent snapshot if purged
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
    v_archive jsonb;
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

    -- Check if live data is purged and archive exists
    v_archive := internal_get_permanent_archive(v_election.id);
    IF v_archive->>'status' = 'complete' AND NOT EXISTS (SELECT 1 FROM voter WHERE has_voted = true) THEN
        RETURN jsonb_build_object(
            'status', 'ok',
            'tally', v_archive->'tally',
            'reconciliation', v_archive->'reconciliation'
        );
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

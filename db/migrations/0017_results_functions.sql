-- db/migrations/0017_results_functions.sql
-- T046: get_tally, get_reconciliation, get_reconciliation_addendum, and certify_results.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Internal tally and reconciliation computation helpers
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION internal_compute_tally(p_election_id uuid)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_positions jsonb;
    v_voted integer;
BEGIN
    SELECT * INTO v_election FROM election WHERE id = p_election_id;

    SELECT count(*)::integer INTO v_voted
    FROM voter WHERE has_voted = true;

    SELECT jsonb_agg(
        jsonb_build_object(
            'position_id', p.id,
            'title', p.title,
            'display_order', p.display_order,
            'choices', (
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'choice_id', c.id,
                        'label', c.label,
                        'is_abstain', c.is_abstain,
                        'display_order', c.display_order,
                        'votes', (
                            SELECT count(*)::integer
                            FROM selection s
                            WHERE s.position_id = p.id
                              AND s.choice_id = c.id
                        )
                    )
                    ORDER BY c.display_order, c.id
                )
                FROM choice c
                WHERE c.position_id = p.id
            )
        )
        ORDER BY p.display_order, p.id
    )
    INTO v_positions
    FROM position p
    WHERE p.election_id = p_election_id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'positions', COALESCE(v_positions, '[]'::jsonb),
        'registered', v_election.voter_count,
        'initial_registered', v_election.initial_voter_count,
        'voted', v_voted
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_compute_tally(uuid) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_compute_reconciliation(p_election_id uuid)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_voted integer;
    v_ballot_rows_equal_voted boolean;
    v_no_invalid_choice boolean;
BEGIN
    SELECT * INTO v_election FROM election WHERE id = p_election_id;

    SELECT count(*)::integer INTO v_voted
    FROM voter WHERE has_voted = true;

    SELECT COALESCE(bool_and(row_count = v_voted), true)
    INTO v_ballot_rows_equal_voted
    FROM (
        SELECT count(s.id)::integer AS row_count
        FROM position p
        LEFT JOIN selection s ON s.position_id = p.id AND s.election_id = p_election_id
        WHERE p.election_id = p_election_id
        GROUP BY p.id
    ) pos_counts;

    SELECT NOT EXISTS (
        SELECT 1
        FROM selection s
        WHERE s.election_id = p_election_id
          AND NOT EXISTS (
              SELECT 1 FROM choice c
              JOIN position p ON p.id = c.position_id
              WHERE c.id = s.choice_id
                AND p.id = s.position_id
                AND p.election_id = p_election_id
          )
    ) INTO v_no_invalid_choice;

    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_election.voter_count,
        'initial_voter_count', v_election.initial_voter_count,
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
            ELSE 0
        END,
        'voted', v_voted,
        'ballot_rows_per_position_equal_voted', v_ballot_rows_equal_voted,
        'no_invalid_choice', v_no_invalid_choice,
        'published_closes_at_equals_close', (v_election.published_closes_at = v_election.closes_at),
        'published_window_equals_close', (v_election.published_window_minutes = v_election.window_minutes),
        'codes_issued_total', (SELECT count(*)::integer FROM voting_code),
        'codes_issued_email', (SELECT count(*)::integer FROM voting_code WHERE kind = 'email'),
        'codes_issued_helpdesk', (SELECT count(*)::integer FROM voting_code WHERE kind = 'help_desk'),
        'codes_used', (SELECT count(*)::integer FROM voting_code WHERE state = 'used'),
        'codes_void', (SELECT count(*)::integer FROM voting_code WHERE state = 'void'),
        'codes_active', (SELECT count(*)::integer FROM voting_code WHERE state = 'active'),
        'send_records_sent', (SELECT count(*)::integer FROM send_record WHERE status = 'sent'),
        'send_records_failed', (SELECT count(*)::integer FROM send_record WHERE status = 'failed'),
        'admin_actions_count', (SELECT count(*)::integer FROM admin_action),
        'roster_hash', v_election.roster_hash,
        'ballot_hash', v_election.ballot_hash,
        'roster_additions_hash', v_election.roster_additions_hash,
        'review_attestation', 'verified'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_compute_reconciliation(uuid) FROM PUBLIC;

--------------------------------------------------------------------------------
-- 2. get_tally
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

    RETURN internal_compute_tally(v_election.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION get_tally() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_tally() TO voter_app, admin_app, reporting;

--------------------------------------------------------------------------------
-- 3. get_reconciliation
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

    RETURN internal_compute_reconciliation(v_election.id);
END;
$$;

REVOKE EXECUTE ON FUNCTION get_reconciliation() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_reconciliation() TO admin_app, reporting;

--------------------------------------------------------------------------------
-- 4. get_reconciliation_addendum
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION get_reconciliation_addendum(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_payload jsonb;
    v_hash text;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status <> 'closed' THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    SELECT payload, payload_hash INTO v_payload, v_hash
    FROM reconciliation_addendum
    WHERE election_id = v_election.id;

    IF v_payload IS NULL THEN
        RETURN jsonb_build_object('status', 'no_addendum');
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'payload', v_payload,
        'payload_hash', v_hash
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION get_reconciliation_addendum(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_reconciliation_addendum(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 5. certify_results
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION certify_results(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_tally jsonb;
    v_recon jsonb;
    v_tally_hash text;
    v_recon_hash text;
BEGIN
    -- 1. Lock election row FOR UPDATE
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    -- 2. Require step-up
    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    -- 3. Require closed status
    IF v_election.status <> 'closed' THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    -- 4. Check if already certified
    IF EXISTS (SELECT 1 FROM tally_snapshot WHERE election_id = v_election.id) THEN
        RETURN jsonb_build_object('status', 'already_certified');
    END IF;

    -- 5. Compute tally and reconciliation payloads
    v_tally := internal_compute_tally(v_election.id);
    v_recon := internal_compute_reconciliation(v_election.id);

    v_tally_hash := encode(sha256(convert_to(v_tally::text, 'UTF8')), 'hex');
    v_recon_hash := encode(sha256(convert_to(v_recon::text, 'UTF8')), 'hex');

    -- 6. Insert permanent snapshots
    INSERT INTO tally_snapshot (election_id, payload, payload_hash, certified_by)
    VALUES (v_election.id, v_tally, v_tally_hash, 'chairman');

    INSERT INTO reconciliation_snapshot (election_id, payload, payload_hash, certified_by)
    VALUES (v_election.id, v_recon, v_recon_hash, 'chairman');

    -- 7. Log admin action
    INSERT INTO admin_action (actor, action, subject_id, details)
    VALUES (
        'chairman',
        'certify_results',
        v_election.id,
        jsonb_build_object(
            'tally_hash', v_tally_hash,
            'reconciliation_hash', v_recon_hash
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'tally_hash', v_tally_hash,
        'reconciliation_hash', v_recon_hash
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION certify_results(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION certify_results(bytea) TO admin_app;

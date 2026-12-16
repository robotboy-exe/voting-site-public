-- db/migrations/0050_active_results_reconciliation.sql
-- T225: active, candidate-only closed tally and redacted reconciliation (FR-021, US4).
--
--   1. internal_compute_tally: candidate-only and image-aware. No Abstain entry and no
--      is_abstain key; choices keep id, label, optional image metadata, order and votes.
--      Positions keep registered / initial_registered / voted for the admin console only
--      (voter_results rebuilds its own payload from named fields and never forwards them).
--   2. internal_compute_reconciliation: drops the dormant code-issuance, code-state,
--      send-record and hardcoded 'verified' attestation values. Keeps the published
--      T / total window vs close values and the derived-grace assertions, the
--      post-freeze additions count and hash, and adds per-position ballot counts with
--      voted-voter parity, duplicate-ballot evidence, redacted administrative-access
--      evidence, and a computed discrepancy list. Every value is a count, hash or
--      assertion: no matric, name, email, voter id, authorization reference or choice.
--   3. certify_results: records the chairman's non-identifying review/discrepancy
--      attestation inside the permanent reconciliation snapshot (computed from the
--      assertions, not hardcoded). Signature and grants are unchanged.
--
-- Each redefined function starts from its latest definition:
--   internal_compute_tally 0047, internal_compute_reconciliation 0043, certify_results 0017.
-- CREATE OR REPLACE keeps existing owners and grants. get_tally, get_reconciliation,
-- reporting_results, voter_results and internal_close_election are NOT redefined here.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. internal_compute_tally: candidate-only, image-aware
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
            'choices', COALESCE((
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'choice_id', c.id,
                        'label', c.label,
                        'image_path', c.image_path,
                        'image_sha256', c.image_sha256,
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
                  AND c.is_abstain = false
            ), '[]'::jsonb)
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

--------------------------------------------------------------------------------
-- 2. internal_compute_reconciliation: active redacted assertions only
--------------------------------------------------------------------------------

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
    v_positions jsonb;
    v_duplicate_rows integer;
    v_no_invalid_choice boolean;
    v_additions_actions integer;
    v_assertions jsonb;
    v_failed jsonb;
BEGIN
    SELECT * INTO v_election FROM election WHERE id = p_election_id;

    SELECT count(*)::integer INTO v_voted
    FROM voter WHERE has_voted = true;

    -- Per-position ballot rows against voted voters. Ballot rows carry no voter id, so
    -- row count equal to the voted count is the evidence that no duplicate ballot got in.
    SELECT COALESCE(jsonb_agg(
               jsonb_build_object(
                   'position_id', pc.position_id,
                   'title', pc.title,
                   'display_order', pc.display_order,
                   'ballot_rows', pc.row_count,
                   'equals_voted', pc.row_count = v_voted
               )
               ORDER BY pc.display_order, pc.position_id
           ), '[]'::jsonb),
           COALESCE(sum(GREATEST(pc.row_count - v_voted, 0)), 0)::integer
    INTO v_positions, v_duplicate_rows
    FROM (
        SELECT p.id AS position_id, p.title, p.display_order,
               count(s.id)::integer AS row_count
        FROM position p
        LEFT JOIN selection s ON s.position_id = p.id AND s.election_id = p_election_id
        WHERE p.election_id = p_election_id
        GROUP BY p.id, p.title, p.display_order
    ) pc;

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

    SELECT count(*)::integer INTO v_additions_actions
    FROM admin_action WHERE action = 'add_voter';

    -- Boolean assertions. A false value is a discrepancy for the chairman's attestation.
    v_assertions := jsonb_build_object(
        'ballot_rows_per_position_equal_voted',
            COALESCE(NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements(v_positions) e
                WHERE (e->>'equals_voted')::boolean = false
            ), true),
        'no_duplicate_ballot_rows', (v_duplicate_rows = 0),
        'no_invalid_choice', v_no_invalid_choice,
        'voted_not_exceeding_registered', (v_voted <= v_election.voter_count),
        'published_closes_at_equals_close',
            COALESCE(v_election.published_closes_at = v_election.closes_at, false),
        'published_window_equals_close',
            COALESCE(v_election.published_window_minutes = v_election.window_minutes, false),
        'derived_grace_equals_session_window',
            COALESCE(v_election.grace_minutes = v_election.session_minutes, false),
        'closed_at_or_after_t_plus_session',
            COALESCE(v_election.closed_at >= v_election.closes_at +
                (v_election.session_minutes || ' minutes')::interval, false),
        'additions_count_matches_actions',
            (CASE WHEN v_election.roster_frozen
                  THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
                  ELSE 0 END) = v_additions_actions,
        'additions_hash_matches_recomputed',
            COALESCE(v_election.roster_additions_hash = internal_roster_additions_hash(), false)
    );

    SELECT COALESCE(jsonb_agg(e.key ORDER BY e.key), '[]'::jsonb)
    INTO v_failed
    FROM jsonb_each(v_assertions) e
    WHERE e.value <> 'true'::jsonb;

    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_election.voter_count,
        'initial_voter_count', v_election.initial_voter_count,
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
            ELSE 0
        END,
        'voted', v_voted,
        'positions', v_positions,
        'duplicate_ballot_rows_found', v_duplicate_rows,
        'admin_actions_count', (SELECT count(*)::integer FROM admin_action),
        'admin_access', jsonb_build_object(
            'sessions_started', (SELECT count(*)::integer FROM admin_session),
            'step_up_sessions',
                (SELECT count(*)::integer FROM admin_session WHERE step_up_at IS NOT NULL),
            'actions_by_actor', COALESCE((
                SELECT jsonb_object_agg(t.actor, t.n)
                FROM (SELECT actor, count(*)::integer AS n FROM admin_action GROUP BY actor) t
            ), '{}'::jsonb),
            'actions_by_type', COALESCE((
                SELECT jsonb_object_agg(t.action, t.n)
                FROM (SELECT action, count(*)::integer AS n FROM admin_action GROUP BY action) t
            ), '{}'::jsonb)
        ),
        'roster_hash', v_election.roster_hash,
        'ballot_hash', v_election.ballot_hash,
        'roster_additions_hash', v_election.roster_additions_hash,
        'discrepancy_count', jsonb_array_length(v_failed),
        'discrepancies', v_failed
    ) || v_assertions;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_compute_reconciliation(uuid) FROM PUBLIC;

--------------------------------------------------------------------------------
-- 3. certify_results: explicit chairman review/discrepancy attestation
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

    -- The chairman's step-up certification is the review attestation. Its outcome is
    -- computed from the reconciliation assertions: nothing is attested as verified when
    -- a discrepancy exists, and the failed assertion names are kept (names only).
    v_recon := v_recon || jsonb_build_object(
        'review_attestation', jsonb_build_object(
            'attested_by', 'chairman',
            'outcome', CASE WHEN (v_recon->>'discrepancy_count')::integer = 0
                            THEN 'no_discrepancy' ELSE 'discrepancies_noted' END,
            'discrepancy_count', (v_recon->>'discrepancy_count')::integer,
            'discrepancies', v_recon->'discrepancies'
        )
    );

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

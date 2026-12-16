-- db/migrations/0047_candidate_image_read_models.sql
-- T215: optional candidate-image path/digest metadata in the voter ballot and
-- in every tally payload, with explicit null when a candidate has no image.
-- Created by schema_owner.
--
-- Redefines (latest earlier definition in parentheses):
--   voter_ballot (0043), internal_compute_tally (0017).
-- internal_compute_tally is the single source for admin_live_tally (0045),
-- get_tally (0025), reporting_results (0021) and certify_results (0017), so the
-- live admin tally, closed tally and newly certified permanent tally_snapshot
-- payloads all carry the metadata without redefining those functions. A
-- tally_snapshot certified before this migration is immutable and keeps its
-- original payload. Paths are relative same-origin (constrained by 0046); no
-- external URL, Abstain entry or percentage is added.
-- CREATE OR REPLACE keeps the existing owners and grants of both functions.

--------------------------------------------------------------------------------
-- 1. voter_ballot: image metadata on each candidate
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_ballot(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session voter_session%ROWTYPE;
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_positions jsonb;
BEGIN
    -- 1. Validate session is active and not expired
    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR v_session.state <> 'active' OR v_session.expires_at <= v_now THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    -- 2. Validate election state & timing
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL OR v_election.status = 'draft' THEN
        RETURN jsonb_build_object('status', 'polls_not_open');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'polls_closed');
    END IF;

    -- After T only T plus the frozen session window remains, and only for a
    -- session issued before T. There is no separate grace value.
    IF v_now >= v_election.closes_at THEN
        IF v_now > v_election.closes_at + (v_election.session_minutes || ' minutes')::interval THEN
            RETURN jsonb_build_object('status', 'polls_closed');
        END IF;
        -- Session must have been issued before closes_at
        IF v_session.issued_at >= v_election.closes_at THEN
            RETURN jsonb_build_object('status', 'polls_closed');
        END IF;
    END IF;

    -- 3. Return election title and positions with choices ordered by display_order
    SELECT jsonb_agg(
        jsonb_build_object(
            'id', p.id,
            'title', p.title,
            'display_order', p.display_order,
            'choices', (
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'id', c.id,
                        'label', c.label,
                        'is_abstain', c.is_abstain,
                        'image_path', c.image_path,
                        'image_sha256', c.image_sha256,
                        'display_order', c.display_order
                    )
                    ORDER BY c.display_order
                )
                FROM choice c
                WHERE c.position_id = p.id
            )
        )
        ORDER BY p.display_order
    )
    INTO v_positions
    FROM position p
    WHERE p.election_id = v_election.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_title', v_election.name,
        'positions', COALESCE(v_positions, '[]'::jsonb)
    );
END;
$$;


--------------------------------------------------------------------------------
-- 2. internal_compute_tally: image metadata on each candidate count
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

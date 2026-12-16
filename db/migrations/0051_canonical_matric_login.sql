-- T237: voter_login normalizes p_matric through the canonical internal_normalize_matric()
-- path (Unicode NFKC, surrounding Unicode-whitespace trim, uppercase), the same function
-- roster import and every roster write already use, so a canonically equivalent matric
-- (full-width characters, non-breaking or ideographic spaces around it, lower case) reaches
-- the stored voter row. Starts from the latest definition, 0049 section 4, and changes only
-- the normalization line. Signature (text, bytea, bytea), ignored p_code_hmac, generic
-- invalid_credentials result, prior-session invalidation, SECURITY DEFINER and the pinned
-- search_path are unchanged.

CREATE OR REPLACE FUNCTION voter_login(p_matric text, p_code_hmac bytea, p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm_matric text;
    v_voter voter%ROWTYPE;
    v_election election%ROWTYPE;
    v_now timestamptz;
    v_mode text;
    v_session_expires_at timestamptz;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL OR v_election.status = 'draft' THEN
        RETURN jsonb_build_object('status', 'polls_not_open');
    END IF;

    v_now := clock_timestamp();
    IF v_election.status = 'closed' THEN
        -- Decided before any matric lookup, so every input gets the same answer.
        IF v_election.results_audience <> 'voters' THEN
            RETURN jsonb_build_object('status', 'polls_closed');
        END IF;
        v_mode := 'results';
    ELSIF v_election.status <> 'open' OR
          (v_election.closes_at IS NOT NULL AND v_now >= v_election.closes_at) THEN
        RETURN jsonb_build_object('status', 'polls_closed');
    ELSE
        v_mode := 'voting';
    END IF;

    v_norm_matric := internal_normalize_matric(p_matric);
    IF v_norm_matric = '' OR p_session_hash IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    SELECT * INTO v_voter
    FROM voter
    WHERE matric_number = v_norm_matric
    FOR UPDATE;

    IF v_voter.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    IF v_mode = 'voting' AND v_voter.has_voted THEN
        RETURN jsonb_build_object('status', 'already_voted');
    END IF;

    UPDATE voter_session
    SET state = 'void'
    WHERE voter_id = v_voter.id AND state = 'active';

    v_session_expires_at := v_now + (v_election.session_minutes || ' minutes')::interval;
    INSERT INTO voter_session (
        voter_id,
        token_hash,
        state,
        mode,
        issued_at,
        expires_at
    ) VALUES (
        v_voter.id,
        p_session_hash,
        'active',
        v_mode,
        v_now,
        v_session_expires_at
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'mode', v_mode,
        'session_expires_at', v_session_expires_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM admin_app;
REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM reporting;
GRANT EXECUTE ON FUNCTION voter_login(text, bytea, bytea) TO voter_app;

-- db/migrations/0026_admin_participation_redaction.sql
-- T141: fix individual-participation exposures in admin-callable functions.
-- Redacts the matric-bound already_voted oracle from admin_issue_helpdesk_code.
-- Returns 'not_eligible' for unvoted-mismatch and already-voted alike.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Redact admin_issue_helpdesk_code participation oracle
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_issue_helpdesk_code(
    p_admin_session_hash bytea,
    p_matric text,
    p_code_hmac bytea
)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_matric text;
    v_voter voter%ROWTYPE;
    v_expires_at timestamptz;
    v_code_id uuid;
BEGIN
    -- 1. Lock election row first
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    -- 2. Validate admin session and step-up freshness
    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'election_closed');
    END IF;

    -- 3. Normalize matric and validate HMAC
    v_matric := internal_normalize_matric(p_matric);
    IF v_matric IS NULL OR v_matric = '' THEN
        RETURN jsonb_build_object('status', 'invalid_matric');
    END IF;

    IF p_code_hmac IS NULL OR octet_length(p_code_hmac) <> 32 THEN
        RETURN jsonb_build_object('status', 'invalid_code_hmac');
    END IF;

    -- 4. Lock voter row
    SELECT * INTO v_voter
    FROM voter
    WHERE matric_number = v_matric
    FOR UPDATE;

    -- Redact individual participation: if voter does not exist OR has already voted,
    -- return identical 'not_eligible' status so chairman cannot determine if a matric has voted.
    IF v_voter.id IS NULL OR v_voter.has_voted = true THEN
        RETURN jsonb_build_object('status', 'not_eligible');
    END IF;

    -- 5. Atomically void any earlier active code for this voter
    UPDATE voting_code
    SET state = 'void'
    WHERE voter_id = v_voter.id
      AND state = 'active';

    -- 6. Insert new help-desk code
    v_expires_at := clock_timestamp() + (v_election.helpdesk_code_minutes || ' minutes')::interval;

    INSERT INTO voting_code (
        voter_id,
        code_hmac,
        kind,
        state,
        issued_at,
        expires_at,
        issued_by
    ) VALUES (
        v_voter.id,
        p_code_hmac,
        'help_desk',
        'active',
        clock_timestamp(),
        v_expires_at,
        'chairman'
    ) RETURNING id INTO v_code_id;

    -- 7. Log append-only action
    INSERT INTO admin_action (actor, action, subject_id, details)
    VALUES (
        'chairman',
        'issue_helpdesk',
        v_voter.id,
        jsonb_build_object(
            'code_id', v_code_id,
            'expires_at', v_expires_at
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'code_id', v_code_id,
        'expires_at', v_expires_at,
        'voter_id', v_voter.id
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_issue_helpdesk_code(bytea, text, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_issue_helpdesk_code(bytea, text, bytea) TO admin_app;

-- db/migrations/0012_add_voter_function.sql
-- T119: canonical post-freeze individual roster addition.
-- Created by schema_owner.

CREATE OR REPLACE FUNCTION admin_add_voter(
    p_admin_session_hash bytea,
    p_matric text,
    p_email text,
    p_authorization_reference text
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
    v_email text;
    v_reference text;
    v_existing_id uuid;
    v_voter_id uuid;
    v_voter_count integer;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;
    IF v_election.status NOT IN ('draft', 'open') THEN
        RETURN jsonb_build_object('status', 'election_closed');
    END IF;

    v_matric := internal_normalize_matric(p_matric);
    v_email := internal_normalize_email(p_email);
    v_reference := internal_normalize_auth_ref(p_authorization_reference);

    IF v_matric IS NULL OR v_matric = '' THEN
        RETURN jsonb_build_object('status', 'invalid_matric');
    END IF;
    IF v_email IS NULL OR v_email = '' THEN
        RETURN jsonb_build_object('status', 'invalid_email');
    END IF;
    IF v_reference IS NULL OR v_reference = '' THEN
        RETURN jsonb_build_object('status', 'invalid_authorization_reference');
    END IF;

    SELECT id INTO v_existing_id
    FROM voter
    WHERE matric_number = v_matric
    FOR UPDATE;

    IF v_existing_id IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'duplicate_matric');
    END IF;

    -- The voter insert trigger and the election count trigger both accept this
    -- addition only inside the transaction-local addition path.
    PERFORM set_config('voting.voter_addition', 'active', true);

    INSERT INTO voter (matric_number, email, has_voted)
    VALUES (v_matric, v_email, false)
    ON CONFLICT (matric_number) DO NOTHING
    RETURNING id INTO v_voter_id;

    IF v_voter_id IS NULL THEN
        RETURN jsonb_build_object('status', 'duplicate_matric');
    END IF;

    UPDATE election
    SET voter_count = voter_count + 1
    WHERE id = v_election.id
    RETURNING voter_count INTO v_voter_count;

    INSERT INTO admin_action (actor, action, subject_id, details)
    VALUES (
        'chairman',
        'add_voter',
        v_voter_id,
        jsonb_build_object(
            'matric_number', v_matric,
            'email', v_email,
            'authorization_reference', v_reference
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'voter_id', v_voter_id,
        'matric_number', v_matric,
        'email', v_email,
        'voter_count', v_voter_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) TO admin_app;

-- db/migrations/0052_addition_audit_redaction.sql
-- T169: redact post-freeze addition audit rows.
-- admin_action keeps the authorization reference, the action ID (its own id) and the
-- internal subject linkage (subject_id = voter.id) for add_voter, and no longer copies
-- the matric number or email into general action details. The identifying list exists
-- only in the temporary reconciliation addendum and the additions hash, both of which
-- already read matric and email from the voter row joined through subject_id
-- (internal_roster_additions_hash 0018, internal_close_election 0043), so neither is
-- redefined here. Existing rows are append-only and are not rewritten; admin_list_actions
-- strips the identifying keys on read so legacy rows cannot reconstruct the list either.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. admin_add_voter: body identical to 0012 except for the audit details.
--    Signature, return payload, grants and pinned search_path are unchanged.
--------------------------------------------------------------------------------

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

    -- T169: authorization reference only. The matric and email stay in the voter
    -- row, reachable through subject_id by the additions hash and the addendum.
    INSERT INTO admin_action (actor, action, subject_id, details)
    VALUES (
        'chairman',
        'add_voter',
        v_voter_id,
        jsonb_build_object('authorization_reference', v_reference)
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

--------------------------------------------------------------------------------
-- 2. admin_list_actions: body identical to 0015 except that identifying keys are
--    stripped from details and subject_id is withheld for add_voter rows.
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_list_actions(p_admin_session_hash bytea, p_limit integer)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_limit integer := p_limit;
    v_actions jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_limit IS NULL OR v_limit <= 0 THEN
        v_limit := 50;
    ELSIF v_limit > 1000 THEN
        v_limit := 1000;
    END IF;

    SELECT jsonb_agg(
        jsonb_build_object(
            'id', a.id,
            'actor', a.actor,
            'action', a.action,
            'subject_id', CASE WHEN a.action = 'add_voter' THEN NULL ELSE a.subject_id END,
            'details', a.details - 'matric_number' - 'email' - 'name',
            'created_at', a.created_at
        )
        ORDER BY a.created_at DESC, a.id DESC
    )
    INTO v_actions
    FROM (
        SELECT *
        FROM admin_action
        ORDER BY created_at DESC, id DESC
        LIMIT v_limit
    ) a;

    RETURN jsonb_build_object(
        'status', 'ok',
        'actions', COALESCE(v_actions, '[]'::jsonb)
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_list_actions(bytea, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_list_actions(bytea, integer) TO admin_app;

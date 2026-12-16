-- T194: active login is matric-only. Dormant code, sender and help-desk
-- functions remain in place but are no longer executable by app roles.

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
    v_session_expires_at timestamptz;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL OR v_election.status = 'draft' THEN
        RETURN jsonb_build_object('status', 'polls_not_open');
    END IF;

    v_now := clock_timestamp();
    IF v_election.status <> 'open' OR
       (v_election.closes_at IS NOT NULL AND v_now >= v_election.closes_at) THEN
        RETURN jsonb_build_object('status', 'polls_closed');
    END IF;

    v_norm_matric := upper(trim(COALESCE(p_matric, '')));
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

    IF v_voter.has_voted THEN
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
        issued_at,
        expires_at
    ) VALUES (
        v_voter.id,
        p_session_hash,
        'active',
        v_now,
        v_session_expires_at
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'session_expires_at', v_session_expires_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM admin_app;
REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM reporting;
GRANT EXECUTE ON FUNCTION voter_login(text, bytea, bytea) TO voter_app;

CREATE OR REPLACE FUNCTION cast_vote(p_session_hash bytea, p_ballot jsonb)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session voter_session%ROWTYPE;
    v_locked_session voter_session%ROWTYPE;
    v_election election%ROWTYPE;
    v_voter voter%ROWTYPE;
    v_now timestamptz;
    v_voter_id uuid;
    v_ballot_len integer;
    v_pos_count integer;
    v_item jsonb;
    v_pos_id_text text;
    v_choice_id_text text;
    v_pos_id uuid;
    v_choice_id uuid;
    v_valid_choice boolean;
    v_rows_flipped integer;
    uuid_regex text := '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';
    seen_positions uuid[] := ARRAY[]::uuid[];
BEGIN
    SELECT * INTO v_election
    FROM election
    LIMIT 1
    FOR SHARE;

    v_now := clock_timestamp();

    IF v_election.id IS NULL OR v_election.status <> 'open' THEN
        RETURN 'polls_closed';
    END IF;

    IF v_now >= v_election.closes_at AND
       v_now > v_election.closes_at + (v_election.grace_minutes || ' minutes')::interval THEN
        RETURN 'polls_closed';
    END IF;

    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR
       v_session.state NOT IN ('active', 'complete') OR
       (v_session.state = 'active' AND v_session.expires_at <= clock_timestamp()) THEN
        RETURN 'invalid_session';
    END IF;

    v_voter_id := v_session.voter_id;

    IF p_ballot IS NULL OR jsonb_typeof(p_ballot) <> 'array' THEN
        RETURN 'invalid_ballot';
    END IF;

    v_ballot_len := jsonb_array_length(p_ballot);
    SELECT count(*)::integer INTO v_pos_count
    FROM position
    WHERE election_id = v_election.id;

    IF v_ballot_len <> v_pos_count OR v_pos_count = 0 THEN
        RETURN 'invalid_ballot';
    END IF;

    FOR v_item IN SELECT * FROM jsonb_array_elements(p_ballot)
    LOOP
        v_pos_id_text := v_item->>'position_id';
        v_choice_id_text := v_item->>'choice_id';

        IF v_pos_id_text IS NULL OR v_choice_id_text IS NULL THEN
            RETURN 'invalid_ballot';
        END IF;

        IF lower(v_pos_id_text) !~ uuid_regex OR lower(v_choice_id_text) !~ uuid_regex THEN
            RETURN 'invalid_ballot';
        END IF;

        BEGIN
            v_pos_id := v_pos_id_text::uuid;
            v_choice_id := v_choice_id_text::uuid;
        EXCEPTION WHEN others THEN
            RETURN 'invalid_ballot';
        END;

        IF v_pos_id = ANY(seen_positions) THEN
            RETURN 'invalid_ballot';
        END IF;
        seen_positions := array_append(seen_positions, v_pos_id);

        SELECT EXISTS (
            SELECT 1
            FROM choice c
            JOIN position p ON p.id = c.position_id
            WHERE c.id = v_choice_id
              AND p.id = v_pos_id
              AND p.election_id = v_election.id
        ) INTO v_valid_choice;

        IF NOT v_valid_choice THEN
            RETURN 'invalid_ballot';
        END IF;
    END LOOP;

    SELECT * INTO v_voter
    FROM voter
    WHERE id = v_voter_id
    FOR NO KEY UPDATE;

    IF v_voter.id IS NULL THEN
        RETURN 'invalid_session';
    END IF;

    SELECT * INTO v_locked_session
    FROM voter_session
    WHERE id = v_session.id
    FOR UPDATE;

    IF v_locked_session.id IS NULL OR
       v_locked_session.state NOT IN ('active', 'complete') OR
       (v_locked_session.state = 'active' AND v_locked_session.expires_at <= clock_timestamp()) THEN
        RETURN 'invalid_session';
    END IF;

    IF v_locked_session.state = 'complete' THEN
        IF v_voter.has_voted = true THEN
            RETURN 'already_voted';
        END IF;
        RETURN 'invalid_session';
    END IF;

    IF v_now >= v_election.closes_at AND v_locked_session.issued_at >= v_election.closes_at THEN
        RETURN 'polls_closed';
    END IF;

    IF v_voter.has_voted = true THEN
        RETURN 'already_voted';
    END IF;

    UPDATE voter
    SET has_voted = true
    WHERE id = v_voter_id AND has_voted = false;

    GET DIAGNOSTICS v_rows_flipped = ROW_COUNT;
    IF v_rows_flipped = 0 THEN
        RETURN 'already_voted';
    END IF;

    FOR v_item IN SELECT * FROM jsonb_array_elements(p_ballot)
    LOOP
        INSERT INTO selection (
            id,
            election_id,
            position_id,
            choice_id
        ) VALUES (
            gen_random_uuid(),
            v_election.id,
            (v_item->>'position_id')::uuid,
            (v_item->>'choice_id')::uuid
        );
    END LOOP;

    UPDATE voter_session
    SET state = 'complete'
    WHERE id = v_locked_session.id AND state = 'active';

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION cast_vote(bytea, jsonb) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION cast_vote(bytea, jsonb) FROM admin_app;
REVOKE EXECUTE ON FUNCTION cast_vote(bytea, jsonb) FROM reporting;
GRANT EXECUTE ON FUNCTION cast_vote(bytea, jsonb) TO voter_app;

REVOKE EXECUTE ON FUNCTION admin_reset_daily_cap(bytea, integer) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION admin_request_send(bytea) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION admin_issue_helpdesk_code(bytea, text, bytea) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION admin_void_code(bytea, uuid, text) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION admin_sender_status(bytea) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION generate_voting_code() FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_start_batch(integer) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_mark_sent(uuid, uuid) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_mark_failed(uuid, uuid, text) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_quota_status() FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION sender_get_schedule() FROM PUBLIC, admin_app, voter_app, reporting;
REVOKE EXECUTE ON FUNCTION purge_expired_codes() FROM PUBLIC, admin_app, voter_app, reporting;

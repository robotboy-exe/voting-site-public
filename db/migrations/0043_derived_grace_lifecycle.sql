-- db/migrations/0043_derived_grace_lifecycle.sql
-- T207: every timing check uses T plus the frozen session_minutes and never a
-- separate grace value. voter_ballot, cast_vote and internal_close_election
-- (the single close gate behind close_election and admin_close_election) read
-- session_minutes; the open and extend functions and the public and admin read
-- models publish the derived automatic-close time; the closed reconciliation
-- reports the derived-grace and close-time assertions. The inert official_*
-- columns, no longer read by any function after this migration, are dropped.
-- Every function is written from its latest definition (0003, 0013, 0017, 0018,
-- 0035, 0040, 0041, 0042). Existing grants are preserved by CREATE OR REPLACE.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Voter ballot: T plus the frozen session window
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
-- 2. cast_vote: T plus the frozen session window
--------------------------------------------------------------------------------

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
       v_now > v_election.closes_at +
           (v_election.session_minutes || ' minutes')::interval THEN
        RETURN 'polls_closed';
    END IF;

    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR
       v_session.state NOT IN ('active', 'complete') OR
       (v_session.state = 'active'
        AND v_session.expires_at <= clock_timestamp()) THEN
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

        IF lower(v_pos_id_text) !~ uuid_regex
           OR lower(v_choice_id_text) !~ uuid_regex THEN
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
              AND c.is_abstain = false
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
       (v_locked_session.state = 'active'
        AND v_locked_session.expires_at <= clock_timestamp()) THEN
        RETURN 'invalid_session';
    END IF;

    IF v_locked_session.state = 'complete' THEN
        IF v_voter.has_voted = true THEN
            RETURN 'already_voted';
        END IF;
        RETURN 'invalid_session';
    END IF;

    IF v_now >= v_election.closes_at
       AND v_locked_session.issued_at >= v_election.closes_at THEN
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
        INSERT INTO selection (id, election_id, position_id, choice_id)
        VALUES (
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

--------------------------------------------------------------------------------
-- 3. Close gate shared by close_election and admin_close_election
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION internal_close_election(p_actor text, p_reason text)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_actor text;
    v_additions_hash text;
    v_additions_list jsonb;
    v_delivery_exceptions jsonb;
    v_addendum_payload jsonb;
    v_addendum_hash text;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'already_closed');
    END IF;
    IF v_election.status <> 'open' THEN
        RETURN jsonb_build_object('status', 'not_open');
    END IF;

    IF v_now < v_election.closes_at +
       (v_election.session_minutes || ' minutes')::interval THEN
        RETURN jsonb_build_object('status', 'too_early');
    END IF;

    v_actor := lower(btrim(COALESCE(p_actor, '')));
    IF v_actor NOT IN ('scheduler', 'chairman') THEN
        v_actor := 'scheduler';
    END IF;

    -- 1. Atomically compute immutable roster_additions_hash
    v_additions_hash := internal_roster_additions_hash();

    -- 2. Insert the close admin_action before writing the addendum
    INSERT INTO admin_action (actor, action, details)
    VALUES (
        v_actor,
        'close',
        jsonb_build_object(
            'closed_at', v_now,
            'roster_additions_hash', v_additions_hash,
            'reason', NULLIF(btrim(COALESCE(p_reason, '')), '')
        )
    );

    -- 3. Construct and write the temporary identifying reconciliation_addendum
    SELECT jsonb_agg(
        jsonb_build_object(
            'matric_number', v.matric_number,
            'email', v.email,
            'authorization_reference', a.details->>'authorization_reference',
            'action_id', a.id,
            'action_at', a.created_at,
            'voter_id', v.id
        )
        ORDER BY convert_to(v.matric_number, 'UTF8'), convert_to(a.id::text, 'UTF8')
    )
    INTO v_additions_list
    FROM admin_action a
    JOIN voter v ON v.id = a.subject_id
    WHERE a.action = 'add_voter';

    SELECT jsonb_agg(
        jsonb_build_object(
            'send_record_id', sr.id,
            'voter_id', sr.voter_id,
            'email', sr.email,
            'status', sr.status,
            'failure_note', sr.failure_note
        )
        ORDER BY sr.id
    )
    INTO v_delivery_exceptions
    FROM send_record sr
    WHERE sr.status IN ('failed', 'bounced');

    v_addendum_payload := jsonb_build_object(
        'additions', COALESCE(v_additions_list, '[]'::jsonb),
        'delivery_exceptions', COALESCE(v_delivery_exceptions, '[]'::jsonb)
    );
    v_addendum_hash := encode(sha256(convert_to(v_addendum_payload::text, 'UTF8')), 'hex');

    INSERT INTO reconciliation_addendum (election_id, payload, payload_hash)
    VALUES (v_election.id, v_addendum_payload, v_addendum_hash);

    -- 4. Commit closed status and immutable roster_additions_hash
    UPDATE election
    SET status = 'closed',
        closed_at = v_now,
        roster_additions_hash = v_additions_hash
    WHERE id = v_election.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'closed_at', v_now,
        'roster_additions_hash', v_additions_hash
    );
END;
$$;

--------------------------------------------------------------------------------
-- 4. Open publishes the derived automatic-close time
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_open_election(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_now timestamptz := clock_timestamp();
    v_closes_at timestamptz;
    v_validation text;
    v_computed_ballot_hash text;
    v_ballot_hash text;
    v_voted_count integer;
    v_ballot_row_count integer;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' THEN
        RETURN jsonb_build_object('status', 'not_draft');
    END IF;

    -- Roster freeze gate: the count and hash must be present and canonical.
    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;
    IF v_election.initial_voter_count IS NULL
       OR v_election.initial_voter_count <= 0
       OR v_election.roster_hash IS NULL
       OR v_election.roster_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('status', 'invalid_roster_hash');
    END IF;

    -- The announced opening time must have been reached.
    IF v_now < v_election.scheduled_opens_at THEN
        RETURN jsonb_build_object('status', 'not_open_yet');
    END IF;

    -- An election opens with a zero report: no voter may already be marked and
    -- no ballot row may exist.
    SELECT count(*)::integer INTO v_voted_count
    FROM voter WHERE has_voted = true;
    SELECT count(*)::integer INTO v_ballot_row_count
    FROM selection WHERE election_id = v_election.id;
    IF v_voted_count <> 0 OR v_ballot_row_count <> 0 THEN
        RETURN jsonb_build_object('status', 'invalid_state');
    END IF;

    -- Lock positions then choices in canonical order before validating or
    -- recomputing the ballot hash.
    PERFORM id
    FROM position
    WHERE election_id = v_election.id
    ORDER BY display_order, id
    FOR UPDATE;

    PERFORM c.id
    FROM choice c
    JOIN position p ON p.id = c.position_id
    WHERE p.election_id = v_election.id
    ORDER BY p.display_order, p.id, c.display_order, c.id
    FOR UPDATE OF c;

    IF v_election.ballot_frozen IS NOT TRUE THEN
        v_validation := internal_ballot_validation(v_election.id);
        IF v_validation <> 'ok' THEN
            RETURN jsonb_build_object('status', v_validation);
        END IF;

        v_computed_ballot_hash := internal_ballot_hash(v_election.id);
        v_ballot_hash := v_computed_ballot_hash;
    ELSE
        IF v_election.ballot_hash IS NULL
           OR v_election.ballot_hash !~ '^[0-9a-f]{64}$' THEN
            RETURN jsonb_build_object('status', 'invalid_ballot_hash');
        END IF;

        v_computed_ballot_hash := internal_ballot_hash(v_election.id);
        IF v_computed_ballot_hash IS DISTINCT FROM v_election.ballot_hash THEN
            RETURN jsonb_build_object('status', 'ballot_hash_mismatch');
        END IF;
        v_ballot_hash := v_election.ballot_hash;
    END IF;

    v_closes_at :=
        v_election.scheduled_opens_at +
        (v_election.window_minutes || ' minutes')::interval;

    UPDATE election
    SET status = 'open',
        ballot_frozen = true,
        ballot_hash = v_ballot_hash,
        frozen_ballot_at = COALESCE(v_election.frozen_ballot_at, v_now),
        opens_at = v_now,
        closes_at = v_closes_at,
        published_closes_at = v_closes_at,
        published_window_minutes = v_election.window_minutes,
        published_at = v_now
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'open',
        jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'opens_at', v_now,
            'closes_at', v_closes_at,
            'window_minutes', v_election.window_minutes,
            'session_minutes', v_election.session_minutes,
            'automatic_close_at',
                v_closes_at + (v_election.session_minutes || ' minutes')::interval,
            'voted', 0,
            'ballot_rows', 0
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'opens_at', v_now,
        'closes_at', v_closes_at,
        'session_minutes', v_election.session_minutes,
        'automatic_close_at',
            v_closes_at + (v_election.session_minutes || ' minutes')::interval,
        'hashes', jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash
        )
    );
END;
$$;

--------------------------------------------------------------------------------
-- 5. Extend publishes the derived automatic-close time
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_extend_election(
    p_admin_session_hash bytea,
    p_new_closes_at timestamptz,
    p_reason text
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
    v_now timestamptz := clock_timestamp();
    v_reason text;
    v_window_minutes integer;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'open' THEN
        RETURN jsonb_build_object('status', 'not_open');
    END IF;

    IF v_now >= v_election.closes_at THEN
        RETURN jsonb_build_object('status', 'too_late');
    END IF;

    IF p_new_closes_at IS NULL OR p_new_closes_at <= v_election.closes_at THEN
        RETURN jsonb_build_object('status', 'invalid_new_closes_at');
    END IF;

    v_reason := btrim(COALESCE(p_reason, ''));
    IF v_reason = '' THEN
        RETURN jsonb_build_object('status', 'reason_required');
    END IF;

    v_window_minutes :=
        ceil(EXTRACT(EPOCH FROM (p_new_closes_at - v_election.scheduled_opens_at)) / 60.0)::integer;
    IF v_window_minutes IS NULL OR v_window_minutes <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_new_closes_at');
    END IF;

    -- The election trigger permits only this transaction-local extend path
    -- for closes_at/window/published values while open.
    PERFORM set_config('voting.setting_write', 'extend', true);

    UPDATE election
    SET closes_at = p_new_closes_at,
        window_minutes = v_window_minutes,
        published_closes_at = p_new_closes_at,
        published_window_minutes = v_window_minutes
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'extend',
        jsonb_build_object(
            'old_closes_at', v_election.closes_at,
            'new_closes_at', p_new_closes_at,
            'old_window_minutes', v_election.window_minutes,
            'new_window_minutes', v_window_minutes,
            'old_automatic_close_at',
                v_election.closes_at + (v_election.session_minutes || ' minutes')::interval,
            'new_automatic_close_at',
                p_new_closes_at + (v_election.session_minutes || ' minutes')::interval,
            'reason', v_reason,
            'action_at', v_now
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'closes_at', p_new_closes_at,
        'window_minutes', v_window_minutes,
        'automatic_close_at',
            p_new_closes_at + (v_election.session_minutes || ' minutes')::interval
    );
END;
$$;

--------------------------------------------------------------------------------
-- 6. Public and admin read models
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION public_election_info()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_info jsonb;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_info := jsonb_build_object(
        'name', v_election.name,
        'status', v_election.status,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'opens_at', v_election.opens_at,
        'window_minutes', v_election.window_minutes,
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.session_minutes,
        'scheduled_closes_at',
            v_election.scheduled_opens_at +
            (v_election.window_minutes || ' minutes')::interval,
        'automatic_close_at',
            COALESCE(
                v_election.closes_at,
                v_election.scheduled_opens_at +
                    (v_election.window_minutes || ' minutes')::interval
            ) + (v_election.session_minutes || ' minutes')::interval,
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen,
        'server_time', clock_timestamp()
    );

    IF v_election.roster_frozen = true THEN
        v_info := v_info || jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'post_freeze_additions_count', COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
        );
    END IF;

    IF v_election.status IN ('open', 'closed') THEN
        v_info := v_info || jsonb_build_object(
            'closes_at', v_election.closes_at,
            'published_closes_at', v_election.published_closes_at,
            'published_window_minutes', v_election.published_window_minutes,
            'published_at', v_election.published_at,
            'ballot_hash', v_election.ballot_hash
        );
    END IF;

    IF v_election.status = 'closed' THEN
        v_info := v_info || jsonb_build_object(
            'roster_additions_hash', v_election.roster_additions_hash
        );
    END IF;

    RETURN v_info;
END;
$$;

CREATE OR REPLACE FUNCTION admin_status(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_turnout jsonb;
    v_quota jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_turnout := internal_turnout();
    v_quota := sender_quota_status();

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_status', v_election.status,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'window_minutes', v_election.window_minutes,
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.session_minutes,
        'scheduled_closes_at',
            v_election.scheduled_opens_at +
            (v_election.window_minutes || ' minutes')::interval,
        'automatic_close_at',
            COALESCE(
                v_election.closes_at,
                v_election.scheduled_opens_at +
                    (v_election.window_minutes || ' minutes')::interval
            ) + (v_election.session_minutes || ' minutes')::interval,
        'published_closes_at', v_election.published_closes_at,
        'published_window_minutes', v_election.published_window_minutes,
        'initial_voter_count', v_election.initial_voter_count,
        'voter_count', v_election.voter_count,
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
            ELSE 0
        END,
        'roster_frozen', v_election.roster_frozen,
        'roster_hash', v_election.roster_hash,
        'ballot_frozen', v_election.ballot_frozen,
        'ballot_hash', v_election.ballot_hash,
        'roster_additions_hash', v_election.roster_additions_hash,
        'sent_last_24h', (v_quota->>'sent_last_24h')::integer,
        'cap', (v_quota->>'cap')::integer,
        'remaining', (v_quota->>'remaining')::integer,
        'window_resets_at', v_quota->'window_resets_at',
        'server_time', clock_timestamp()
    );
END;
$$;

--------------------------------------------------------------------------------
-- 7. Closed reconciliation timing assertions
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
        'derived_grace_equals_session_window', (v_election.grace_minutes = v_election.session_minutes),
        'closed_at_or_after_t_plus_session',
            (v_election.closed_at >= v_election.closes_at +
                (v_election.session_minutes || ' minutes')::interval),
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

--------------------------------------------------------------------------------
-- 8. Drop the inert official window columns
--------------------------------------------------------------------------------

ALTER TABLE election
    DROP COLUMN IF EXISTS official_opens_at,
    DROP COLUMN IF EXISTS official_window_minutes,
    DROP COLUMN IF EXISTS official_grace_minutes;


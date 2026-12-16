-- db/migrations/0049_voter_results_access.sql
-- T222: post-close, matric-authenticated voter results (FR-026, Constitution V).
--
--   1. voter_session.mode ('voting' | 'results'); every existing row is 'voting'.
--   2. election.results_audience is constrained to 'voters' (default) or 'admin_only';
--      legacy values are mapped: voters_and_observers -> voters, observers_only -> admin_only
--      (the more restrictive reading is kept for the observer-only value).
--   3. admin_set_settings accepts only the new values.
--   4. voter_login (three-argument, p_code_hmac ignored) creates a results-mode session after
--      committed close for an eligible matric when results_audience = 'voters'.
--   5. voter_ballot and cast_vote refuse any session whose mode is not 'voting'.
--   6. voter_results(p_session_hash) returns closed per-position candidate counts and
--      optional image metadata only: no registered, voted, turnout, reconciliation,
--      Abstain entry or percentage. voter_app gains EXECUTE on it and nothing else.
--
-- Each redefined function starts from its latest definition:
--   admin_set_settings 0042, voter_login 0039, voter_ballot 0047, cast_vote 0043.
-- CREATE OR REPLACE keeps the existing owners and grants of those four functions.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Session mode
--------------------------------------------------------------------------------

ALTER TABLE voter_session
    ADD COLUMN mode text NOT NULL DEFAULT 'voting'
        CONSTRAINT voter_session_mode_check CHECK (mode IN ('voting', 'results'));

--------------------------------------------------------------------------------
-- 2. results_audience: 'voters' (default) or 'admin_only'
--------------------------------------------------------------------------------

ALTER TABLE election DROP CONSTRAINT election_results_audience_check;

-- The state guard refuses any settings change outside draft. The owner-run mapping of legacy
-- values is a data migration, so the guard is switched off for this one statement only and
-- switched back on in the same transaction.
ALTER TABLE election DISABLE TRIGGER trg_election_state;
UPDATE election
SET results_audience = CASE results_audience
        WHEN 'voters_and_observers' THEN 'voters'
        WHEN 'observers_only' THEN 'admin_only'
    END
WHERE results_audience IN ('voters_and_observers', 'observers_only');
ALTER TABLE election ENABLE TRIGGER trg_election_state;

ALTER TABLE election ALTER COLUMN results_audience SET DEFAULT 'voters';
ALTER TABLE election
    ADD CONSTRAINT election_results_audience_check
        CHECK (results_audience IN ('voters', 'admin_only'));

--------------------------------------------------------------------------------
-- 3. admin_set_settings: new audience values (from 0042)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_set_settings(p_admin_session_hash bytea, p_settings jsonb)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_key text;
    v_allowed text[] := ARRAY[
        'session_minutes',
        'max_wrong_attempts',
        'cooldown_minutes',
        'helpdesk_code_minutes',
        'admin_idle_minutes',
        'step_up_minutes',
        'dispute_window_days',
        'results_audience'
    ];
    v_session_minutes integer;
    v_grace_minutes integer;
    v_max_wrong_attempts integer;
    v_cooldown_minutes integer;
    v_helpdesk_code_minutes integer;
    v_admin_idle_minutes integer;
    v_step_up_minutes integer;
    v_dispute_window_days integer;
    v_results_audience text;
    v_old jsonb;
    v_new jsonb;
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

    IF p_settings IS NULL OR jsonb_typeof(p_settings) <> 'object' THEN
        RETURN jsonb_build_object('status', 'invalid_settings');
    END IF;

    FOR v_key IN SELECT jsonb_object_keys(p_settings) LOOP
        IF NOT (v_key = ANY(v_allowed)) THEN
            RETURN jsonb_build_object('status', 'invalid_settings');
        END IF;

        IF v_key = 'results_audience' THEN
            IF jsonb_typeof(p_settings->v_key) <> 'string' THEN
                RETURN jsonb_build_object('status', 'invalid_settings');
            END IF;
        ELSE
            IF jsonb_typeof(p_settings->v_key) <> 'number'
               OR (p_settings->>v_key) !~ '^[0-9]+$' THEN
                RETURN jsonb_build_object('status', 'invalid_settings');
            END IF;
        END IF;
    END LOOP;

    v_session_minutes := CASE WHEN p_settings ? 'session_minutes'
        THEN (p_settings->>'session_minutes')::integer ELSE v_election.session_minutes END;
    -- Grace is derived: always exactly the session window.
    v_grace_minutes := v_session_minutes;
    v_max_wrong_attempts := CASE WHEN p_settings ? 'max_wrong_attempts'
        THEN (p_settings->>'max_wrong_attempts')::integer ELSE v_election.max_wrong_attempts END;
    v_cooldown_minutes := CASE WHEN p_settings ? 'cooldown_minutes'
        THEN (p_settings->>'cooldown_minutes')::integer ELSE v_election.cooldown_minutes END;
    v_helpdesk_code_minutes := CASE WHEN p_settings ? 'helpdesk_code_minutes'
        THEN (p_settings->>'helpdesk_code_minutes')::integer ELSE v_election.helpdesk_code_minutes END;
    v_admin_idle_minutes := CASE WHEN p_settings ? 'admin_idle_minutes'
        THEN (p_settings->>'admin_idle_minutes')::integer ELSE v_election.admin_idle_minutes END;
    v_step_up_minutes := CASE WHEN p_settings ? 'step_up_minutes'
        THEN (p_settings->>'step_up_minutes')::integer ELSE v_election.step_up_minutes END;
    v_dispute_window_days := CASE WHEN p_settings ? 'dispute_window_days'
        THEN (p_settings->>'dispute_window_days')::integer ELSE v_election.dispute_window_days END;
    v_results_audience := CASE WHEN p_settings ? 'results_audience'
        THEN (p_settings->>'results_audience') ELSE v_election.results_audience END;

    IF v_session_minutes <= 0
       OR v_grace_minutes < 0
       OR v_max_wrong_attempts <= 0
       OR v_cooldown_minutes <= 0
       OR v_helpdesk_code_minutes <= 0
       OR v_admin_idle_minutes <= 0
       OR v_step_up_minutes <= 0
       OR v_dispute_window_days <= 0
       OR v_results_audience NOT IN ('voters', 'admin_only') THEN
        RETURN jsonb_build_object('status', 'invalid_settings');
    END IF;

    v_old := jsonb_build_object(
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.grace_minutes,
        'max_wrong_attempts', v_election.max_wrong_attempts,
        'cooldown_minutes', v_election.cooldown_minutes,
        'helpdesk_code_minutes', v_election.helpdesk_code_minutes,
        'admin_idle_minutes', v_election.admin_idle_minutes,
        'step_up_minutes', v_election.step_up_minutes,
        'dispute_window_days', v_election.dispute_window_days,
        'results_audience', v_election.results_audience
    );

    v_new := jsonb_build_object(
        'session_minutes', v_session_minutes,
        'grace_minutes', v_grace_minutes,
        'max_wrong_attempts', v_max_wrong_attempts,
        'cooldown_minutes', v_cooldown_minutes,
        'helpdesk_code_minutes', v_helpdesk_code_minutes,
        'admin_idle_minutes', v_admin_idle_minutes,
        'step_up_minutes', v_step_up_minutes,
        'dispute_window_days', v_dispute_window_days,
        'results_audience', v_results_audience
    );

    UPDATE election
    SET session_minutes = v_session_minutes,
        max_wrong_attempts = v_max_wrong_attempts,
        cooldown_minutes = v_cooldown_minutes,
        helpdesk_code_minutes = v_helpdesk_code_minutes,
        admin_idle_minutes = v_admin_idle_minutes,
        step_up_minutes = v_step_up_minutes,
        dispute_window_days = v_dispute_window_days,
        results_audience = v_results_audience
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'settings',
        jsonb_build_object('old', v_old, 'new', v_new)
    );

    RETURN jsonb_build_object('status', 'ok', 'settings', v_new);
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_set_settings(bytea, jsonb) FROM PUBLIC;

--------------------------------------------------------------------------------
-- 4. voter_login: voting session while open, results session after close (from 0039)
--------------------------------------------------------------------------------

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

--------------------------------------------------------------------------------
-- 5. voter_ballot (from 0047) and cast_vote (from 0043): voting-mode sessions only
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
    -- 1. Validate session is an active, unexpired voting-mode session (a results
    --    session never reaches a ballot)
    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR v_session.state <> 'active' OR v_session.mode <> 'voting'
       OR v_session.expires_at <= v_now THEN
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
       v_session.mode <> 'voting' OR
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
       v_locked_session.mode <> 'voting' OR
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
-- 6. voter_results: closed, audience-gated, results-session-gated, count-only
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_results(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session voter_session%ROWTYPE;
    v_election election%ROWTYPE;
    v_snapshot tally_snapshot%ROWTYPE;
    v_tally jsonb;
    v_positions jsonb;
BEGIN
    -- No-prior-write guard: refuse inside a transaction that already wrote.
    IF pg_current_xact_id_if_assigned() IS NOT NULL THEN
        RETURN jsonb_build_object('status', 'refused_writing_transaction');
    END IF;

    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF p_session_hash IS NULL
       OR v_session.id IS NULL
       OR v_session.state <> 'active'
       OR v_session.mode <> 'results'
       OR v_session.expires_at <= clock_timestamp() THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL OR v_election.status <> 'closed' THEN
        RETURN jsonb_build_object('status', 'not_closed');
    END IF;

    IF v_election.results_audience <> 'voters' THEN
        RETURN jsonb_build_object('status', 'audience_refused');
    END IF;

    -- Same source as get_tally: the certified snapshot once voter records are purged,
    -- otherwise the live computation over the committed closed state.
    SELECT * INTO v_snapshot FROM tally_snapshot WHERE election_id = v_election.id;
    IF v_snapshot.id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM voter WHERE has_voted = true) THEN
        v_tally := v_snapshot.payload;
    ELSE
        v_tally := internal_compute_tally(v_election.id);
    END IF;

    -- Rebuild the payload from named fields only, so no registered, voted, turnout,
    -- reconciliation, Abstain or percentage value can pass through.
    SELECT COALESCE(jsonb_agg(
        jsonb_build_object(
            'position_id', p.pos->'position_id',
            'title', p.pos->'title',
            'display_order', p.pos->'display_order',
            'choices', COALESCE((
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'choice_id', c.ch->'choice_id',
                        'label', c.ch->'label',
                        'image_path', c.ch->'image_path',
                        'image_sha256', c.ch->'image_sha256',
                        'display_order', c.ch->'display_order',
                        'votes', c.ch->'votes'
                    )
                    ORDER BY c.ord
                )
                FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(p.pos->'choices') = 'array'
                         THEN p.pos->'choices' ELSE '[]'::jsonb END
                ) WITH ORDINALITY AS c(ch, ord)
                WHERE COALESCE((c.ch->>'is_abstain')::boolean, false) = false
            ), '[]'::jsonb)
        )
        ORDER BY p.ord
    ), '[]'::jsonb)
    INTO v_positions
    FROM jsonb_array_elements(
        CASE WHEN jsonb_typeof(v_tally->'positions') = 'array'
             THEN v_tally->'positions' ELSE '[]'::jsonb END
    ) WITH ORDINALITY AS p(pos, ord);

    RETURN jsonb_build_object('status', 'ok', 'positions', v_positions);
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_results(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_results(bytea) TO voter_app;

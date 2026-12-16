-- db/migrations/0040_candidate_only_ballot.sql
-- T200: candidate-only ballots with no Abstain choice.
-- Created by schema_owner.

-- Remove legacy draft Abstain rows before making the invariant structural.
DELETE FROM choice WHERE is_abstain = true;

DROP INDEX IF EXISTS choice_abstain_idx;

ALTER TABLE choice
    ADD CONSTRAINT choice_is_abstain_false CHECK (is_abstain = false);

CREATE OR REPLACE FUNCTION internal_ballot_validation(p_election_id uuid)
RETURNS text
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM position WHERE election_id = p_election_id) THEN
        RETURN 'empty_ballot';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM position p
        WHERE p.election_id = p_election_id
          AND p.title = ''
    ) THEN
        RETURN 'invalid_ballot';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM position p
        WHERE p.election_id = p_election_id
          AND (
              NOT EXISTS (SELECT 1 FROM choice c WHERE c.position_id = p.id)
              OR EXISTS (
                  SELECT 1 FROM choice c
                  WHERE c.position_id = p.id AND c.is_abstain = true
              )
              OR EXISTS (
                  SELECT 1 FROM choice c
                  WHERE c.position_id = p.id AND c.label = ''
              )
          )
    ) THEN
        RETURN 'invalid_ballot';
    END IF;

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_ballot_validation(uuid)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

CREATE OR REPLACE FUNCTION internal_ballot_hash(p_election_id uuid)
RETURNS text
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_positions text := '';
    v_position_json text;
    v_choices text;
    v_choice_json text;
    v_pos record;
    v_choice record;
BEGIN
    FOR v_pos IN
        SELECT id, title, display_order
        FROM position
        WHERE election_id = p_election_id
        ORDER BY display_order, id
    LOOP
        v_choices := '';
        FOR v_choice IN
            SELECT id, label, display_order
            FROM choice
            WHERE position_id = v_pos.id
            ORDER BY display_order, id
        LOOP
            v_choice_json :=
                '{"display_order":' || v_choice.display_order::text ||
                ',"id":"' || v_choice.id::text ||
                '","is_abstain":false' ||
                ',"label":' || to_jsonb(v_choice.label)::text || '}';
            IF v_choices = '' THEN
                v_choices := v_choice_json;
            ELSE
                v_choices := v_choices || ',' || v_choice_json;
            END IF;
        END LOOP;

        v_position_json :=
            '{"choices":[' || v_choices || ']' ||
            ',"display_order":' || v_pos.display_order::text ||
            ',"id":"' || v_pos.id::text ||
            '","title":' || to_jsonb(v_pos.title)::text || '}';

        IF v_positions = '' THEN
            v_positions := v_position_json;
        ELSE
            v_positions := v_positions || ',' || v_position_json;
        END IF;
    END LOOP;

    RETURN encode(sha256(convert_to('[' || v_positions || ']', 'UTF8')), 'hex');
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_ballot_hash(uuid)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

CREATE OR REPLACE FUNCTION admin_upsert_ballot(p_admin_session_hash bytea, p_ballot jsonb)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_pos record;
    v_choice record;
    v_title text;
    v_label text;
    v_order integer;
    v_choice_order integer;
    v_titles text[] := '{}';
    v_orders integer[] := '{}';
    v_choice_labels text[];
    v_choice_orders integer[];
    v_choices jsonb;
    v_normalized jsonb := '[]'::jsonb;
    v_position_id uuid;
    v_position_count integer := 0;
    v_choice_count integer := 0;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' OR v_election.ballot_frozen = true THEN
        RETURN jsonb_build_object('status', 'ballot_frozen');
    END IF;

    IF p_ballot IS NULL OR jsonb_typeof(p_ballot) <> 'array'
       OR jsonb_array_length(p_ballot) = 0 THEN
        RETURN jsonb_build_object('status', 'invalid_ballot');
    END IF;

    FOR v_pos IN SELECT value AS row_data FROM jsonb_array_elements(p_ballot) LOOP
        IF jsonb_typeof(v_pos.row_data) <> 'object' THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;

        v_title := internal_normalize_label(v_pos.row_data->>'title');
        IF v_title IS NULL OR v_title = ''
           OR (v_pos.row_data->>'display_order') IS NULL
           OR (v_pos.row_data->>'display_order') !~ '^[0-9]+$' THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;
        v_order := (v_pos.row_data->>'display_order')::integer;

        IF v_order = ANY(v_orders) OR v_title = ANY(v_titles) THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;

        IF jsonb_typeof(v_pos.row_data->'choices') <> 'array'
           OR jsonb_array_length(v_pos.row_data->'choices') = 0 THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;

        v_choice_labels := '{}';
        v_choice_orders := '{}';
        v_choices := '[]'::jsonb;

        FOR v_choice IN
            SELECT value AS row_data
            FROM jsonb_array_elements(v_pos.row_data->'choices')
        LOOP
            IF jsonb_typeof(v_choice.row_data) <> 'object' THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;

            v_label := internal_normalize_label(v_choice.row_data->>'label');
            IF v_label IS NULL OR v_label = ''
               OR (v_choice.row_data->>'display_order') IS NULL
               OR (v_choice.row_data->>'display_order') !~ '^[0-9]+$' THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;

            IF v_choice.row_data ? 'is_abstain' THEN
                IF jsonb_typeof(v_choice.row_data->'is_abstain') <> 'boolean'
                   OR (v_choice.row_data->>'is_abstain')::boolean THEN
                    RETURN jsonb_build_object('status', 'invalid_ballot');
                END IF;
            END IF;

            v_choice_order := (v_choice.row_data->>'display_order')::integer;
            IF v_choice_order = ANY(v_choice_orders)
               OR v_label = ANY(v_choice_labels) THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;

            v_choice_labels := array_append(v_choice_labels, v_label);
            v_choice_orders := array_append(v_choice_orders, v_choice_order);
            v_choices := v_choices || jsonb_build_object(
                'label', v_label,
                'is_abstain', false,
                'display_order', v_choice_order
            );
        END LOOP;

        v_titles := array_append(v_titles, v_title);
        v_orders := array_append(v_orders, v_order);
        v_normalized := v_normalized || jsonb_build_object(
            'title', v_title,
            'display_order', v_order,
            'choices', v_choices
        );
    END LOOP;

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

    DELETE FROM choice
    WHERE position_id IN (
        SELECT id FROM position WHERE election_id = v_election.id
    );
    DELETE FROM position WHERE election_id = v_election.id;

    FOR v_pos IN
        SELECT value AS row_data
        FROM jsonb_array_elements(v_normalized)
        ORDER BY (value->>'display_order')::integer
    LOOP
        INSERT INTO position (election_id, title, display_order)
        VALUES (
            v_election.id,
            v_pos.row_data->>'title',
            (v_pos.row_data->>'display_order')::integer
        )
        RETURNING id INTO v_position_id;
        v_position_count := v_position_count + 1;

        FOR v_choice IN
            SELECT value AS row_data
            FROM jsonb_array_elements(v_pos.row_data->'choices')
            ORDER BY (value->>'display_order')::integer
        LOOP
            INSERT INTO choice (position_id, label, is_abstain, display_order)
            VALUES (
                v_position_id,
                v_choice.row_data->>'label',
                false,
                (v_choice.row_data->>'display_order')::integer
            );
            v_choice_count := v_choice_count + 1;
        END LOOP;
    END LOOP;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'update_ballot',
        jsonb_build_object(
            'position_count', v_position_count,
            'choice_count', v_choice_count
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'position_count', v_position_count,
        'choice_count', v_choice_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb)
    FROM PUBLIC, voter_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;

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
           (v_election.grace_minutes || ' minutes')::interval THEN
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

REVOKE EXECUTE ON FUNCTION cast_vote(bytea, jsonb)
    FROM PUBLIC, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION cast_vote(bytea, jsonb) TO voter_app;

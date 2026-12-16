-- db/migrations/0054_ballot_screen_groups.sql
-- T240: optional presentation group per position (position.screen_group), exposed as the
-- optional JSON key "group". Presentation-only: it is NOT part of internal_ballot_hash.
--
-- Numbered 0054 because 0053 is already taken by T238 (voter names); T240's text said 0053.
-- Starting points (latest definitions before this file):
--   admin_upsert_ballot 0046, admin_get_ballot 0046, voter_ballot 0053.
-- Not touched: cast_vote (0049), internal_ballot_hash (0046), public_election_info, selection,
--   trg_position_freeze_guard (0006). The existing guard already fires on every INSERT, UPDATE
--   and DELETE of a position, so the new column freezes with the position without a change.

ALTER TABLE position
    ADD COLUMN screen_group integer
    CONSTRAINT position_screen_group_positive CHECK (screen_group IS NULL OR screen_group >= 1);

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
    v_group integer;
    v_choice_order integer;
    v_image_path text;
    v_image_sha text;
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

        -- Optional presentation group: absent or JSON null, or an integer of at least 1.
        -- Any other type or value is rejected here, before any write or audit action.
        v_group := NULL;
        IF v_pos.row_data ? 'group'
           AND jsonb_typeof(v_pos.row_data->'group') <> 'null' THEN
            IF jsonb_typeof(v_pos.row_data->'group') <> 'number'
               OR (v_pos.row_data->>'group') !~ '^[1-9][0-9]{0,8}$' THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;
            v_group := (v_pos.row_data->>'group')::integer;
        END IF;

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

            -- Optional candidate-image metadata: both fields absent/null, or both
            -- text, the digest lowercase SHA-256 and the path a same-origin relative
            -- path whose basename is the digest-named .webp file.
            v_image_path := NULL;
            v_image_sha := NULL;
            IF v_choice.row_data ? 'image_path'
               AND jsonb_typeof(v_choice.row_data->'image_path') <> 'null' THEN
                IF jsonb_typeof(v_choice.row_data->'image_path') <> 'string' THEN
                    RETURN jsonb_build_object('status', 'invalid_ballot');
                END IF;
                v_image_path := v_choice.row_data->>'image_path';
            END IF;
            IF v_choice.row_data ? 'image_sha256'
               AND jsonb_typeof(v_choice.row_data->'image_sha256') <> 'null' THEN
                IF jsonb_typeof(v_choice.row_data->'image_sha256') <> 'string' THEN
                    RETURN jsonb_build_object('status', 'invalid_ballot');
                END IF;
                v_image_sha := v_choice.row_data->>'image_sha256';
            END IF;
            IF (v_image_path IS NULL) <> (v_image_sha IS NULL) THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;
            IF v_image_path IS NOT NULL AND (
                   v_image_sha !~ '^[0-9a-f]{64}$'
                   OR v_image_path !~ '^([a-z0-9_-]+/)*[0-9a-f]{64}[.]webp$'
                   OR right(v_image_path, 69) <> v_image_sha || '.webp'
               ) THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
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
                'display_order', v_choice_order,
                'image_path', to_jsonb(v_image_path),
                'image_sha256', to_jsonb(v_image_sha)
            );
        END LOOP;

        v_titles := array_append(v_titles, v_title);
        v_orders := array_append(v_orders, v_order);
        v_normalized := v_normalized || jsonb_build_object(
            'title', v_title,
            'display_order', v_order,
            'group', to_jsonb(v_group),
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
        INSERT INTO position (election_id, title, display_order, screen_group)
        VALUES (
            v_election.id,
            v_pos.row_data->>'title',
            (v_pos.row_data->>'display_order')::integer,
            (v_pos.row_data->>'group')::integer
        )
        RETURNING id INTO v_position_id;
        v_position_count := v_position_count + 1;

        FOR v_choice IN
            SELECT value AS row_data
            FROM jsonb_array_elements(v_pos.row_data->'choices')
            ORDER BY (value->>'display_order')::integer
        LOOP
            INSERT INTO choice (position_id, label, is_abstain, display_order,
                                image_path, image_sha256)
            VALUES (
                v_position_id,
                v_choice.row_data->>'label',
                false,
                (v_choice.row_data->>'display_order')::integer,
                v_choice.row_data->>'image_path',
                v_choice.row_data->>'image_sha256'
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

CREATE OR REPLACE FUNCTION admin_get_ballot(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_election election%ROWTYPE;
    v_positions jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    SELECT coalesce(jsonb_agg(
        jsonb_build_object(
            'id', p.id,
            'title', p.title,
            'display_order', p.display_order,
            'choices', (
                SELECT coalesce(jsonb_agg(
                    jsonb_build_object(
                        'id', c.id,
                        'label', c.label,
                        'is_abstain', c.is_abstain,
                        'image_path', c.image_path,
                        'image_sha256', c.image_sha256,
                        'display_order', c.display_order
                    )
                    ORDER BY c.display_order, c.id
                ), '[]'::jsonb)
                FROM choice c
                WHERE c.position_id = p.id
            )
        ) || CASE WHEN p.screen_group IS NULL THEN '{}'::jsonb
                  ELSE jsonb_build_object('group', p.screen_group) END
        ORDER BY p.display_order, p.id
    ), '[]'::jsonb)
    INTO v_positions
    FROM position p
    WHERE p.election_id = v_election.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'ballot_frozen', v_election.ballot_frozen,
        'ballot_hash', v_election.ballot_hash,
        'position_count', jsonb_array_length(v_positions),
        'positions', v_positions
    );
END;
$$;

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
    v_voter_name text;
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
        ) || CASE WHEN p.screen_group IS NULL THEN '{}'::jsonb
                  ELSE jsonb_build_object('group', p.screen_group) END
        ORDER BY p.display_order
    )
    INTO v_positions
    FROM position p
    WHERE p.election_id = v_election.id;

    SELECT name INTO v_voter_name FROM voter WHERE id = v_session.voter_id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_title', v_election.name,
        'voter_name', v_voter_name,
        'positions', COALESCE(v_positions, '[]'::jsonb)
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb)
    FROM PUBLIC, voter_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;

REVOKE EXECUTE ON FUNCTION admin_get_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_get_ballot(bytea) TO admin_app;

REVOKE EXECUTE ON FUNCTION voter_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_ballot(bytea) TO voter_app;

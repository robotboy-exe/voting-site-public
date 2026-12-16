-- db/migrations/0046_candidate_image_metadata.sql
-- T214: optional same-origin candidate-image metadata on choice, bound into the
-- canonical ballot hash and frozen with the ballot.
-- Created by schema_owner.
--
-- Redefines (latest earlier definition in parentheses):
--   internal_ballot_hash (0040), admin_upsert_ballot (0040), admin_get_ballot (0034).
-- trg_choice_freeze_guard (0006) already blocks INSERT/UPDATE/DELETE on choice
-- once the ballot is frozen or the election leaves draft, so the new columns
-- freeze with the ballot without redefining it.

--------------------------------------------------------------------------------
-- 1. Columns and constraints
--------------------------------------------------------------------------------

ALTER TABLE choice
    ADD COLUMN image_path text NULL,
    ADD COLUMN image_sha256 text NULL;

-- Both fields null or both set.
ALTER TABLE choice
    ADD CONSTRAINT choice_image_pair
    CHECK ((image_path IS NULL) = (image_sha256 IS NULL));

-- Lowercase SHA-256 digest.
ALTER TABLE choice
    ADD CONSTRAINT choice_image_sha256_format
    CHECK (image_sha256 IS NULL OR image_sha256 ~ '^[0-9a-f]{64}$');

-- Relative same-origin path (no scheme, host, leading slash, dot segment or
-- query), made only of lowercase directory segments and a digest-named .webp
-- basename that equals image_sha256.
ALTER TABLE choice
    ADD CONSTRAINT choice_image_path_format
    CHECK (
        image_path IS NULL
        OR (
            image_path ~ '^([a-z0-9_-]+/)*[0-9a-f]{64}[.]webp$'
            AND right(image_path, 69) = image_sha256 || '.webp'
        )
    );

-- Only real candidates carry image metadata (is_abstain is always false).
ALTER TABLE choice
    ADD CONSTRAINT choice_image_real_candidate_only
    CHECK (is_abstain = false OR image_path IS NULL);

--------------------------------------------------------------------------------
-- 2. Canonical ballot hash binds explicit image_path and image_sha256
--------------------------------------------------------------------------------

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
            SELECT id, label, display_order, image_path, image_sha256
            FROM choice
            WHERE position_id = v_pos.id
            ORDER BY display_order, id
        LOOP
            v_choice_json :=
                '{"display_order":' || v_choice.display_order::text ||
                ',"id":"' || v_choice.id::text || '"' ||
                ',"image_path":' || COALESCE(to_jsonb(v_choice.image_path)::text, 'null') ||
                ',"image_sha256":' || COALESCE(to_jsonb(v_choice.image_sha256)::text, 'null') ||
                ',"is_abstain":false' ||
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

--------------------------------------------------------------------------------
-- 3. admin_upsert_ballot accepts optional paired image metadata
--------------------------------------------------------------------------------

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

REVOKE EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb)
    FROM PUBLIC, voter_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;

--------------------------------------------------------------------------------
-- 4. admin_get_ballot returns the image metadata (explicit null when absent)
--------------------------------------------------------------------------------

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
        )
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

REVOKE EXECUTE ON FUNCTION admin_get_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_get_ballot(bytea) TO admin_app;

-- db/migrations/0009_roster_ballot_functions.sql
-- T032: roster import/freeze, ballot upsert/freeze, and the combined freeze.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- Canonical normalization, length-prefix encoding and hash helpers
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION internal_trim_unicode(p_text text)
RETURNS text
LANGUAGE sql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT btrim(
        COALESCE(p_text, ''),
        ' ' || chr(9) || chr(10) || chr(11) || chr(12) || chr(13) ||
        chr(160) || chr(5760) || chr(8192) || chr(8193) || chr(8194) ||
        chr(8195) || chr(8196) || chr(8197) || chr(8198) || chr(8199) ||
        chr(8200) || chr(8201) || chr(8202) || chr(8232) || chr(8233) ||
        chr(8239) || chr(8287) || chr(12288) || chr(65279)
    );
$$;

REVOKE EXECUTE ON FUNCTION internal_trim_unicode(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_normalize_matric(p_matric text)
RETURNS text
LANGUAGE sql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT upper(internal_trim_unicode(normalize(COALESCE(p_matric, ''), NFKC)));
$$;

REVOKE EXECUTE ON FUNCTION internal_normalize_matric(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_normalize_email(p_email text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm text;
    v_at integer;
    v_local text;
    v_domain text;
BEGIN
    v_norm := internal_trim_unicode(normalize(COALESCE(p_email, ''), NFC));
    v_at := strpos(v_norm, '@');

    IF v_at <= 1 OR v_at = length(v_norm) THEN
        RETURN NULL;
    END IF;
    IF strpos(substr(v_norm, v_at + 1), '@') > 0 THEN
        RETURN NULL;
    END IF;

    v_local := substr(v_norm, 1, v_at - 1);
    v_domain := lower(substr(v_norm, v_at + 1));

    IF v_local ~ '[[:space:][:cntrl:]]' OR v_domain ~ '[[:space:][:cntrl:]]' THEN
        RETURN NULL;
    END IF;

    RETURN v_local || '@' || v_domain;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_normalize_email(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_normalize_auth_ref(p_reference text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm text;
BEGIN
    v_norm := normalize(COALESCE(p_reference, ''), NFKC);
    v_norm := regexp_replace(v_norm, '[[:space:]]+', ' ', 'g');
    v_norm := btrim(v_norm, ' ');

    IF v_norm ~ '[[:cntrl:]]' THEN
        RETURN NULL;
    END IF;

    RETURN v_norm;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_normalize_auth_ref(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_normalize_label(p_label text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm text;
BEGIN
    v_norm := internal_trim_unicode(normalize(COALESCE(p_label, ''), NFC));

    IF v_norm ~ '[[:cntrl:]]' THEN
        RETURN NULL;
    END IF;

    RETURN v_norm;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_normalize_label(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_field(p_text text)
RETURNS text
LANGUAGE sql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT octet_length(p_text)::text || ':' || p_text;
$$;

REVOKE EXECUTE ON FUNCTION internal_field(text) FROM PUBLIC;


CREATE OR REPLACE FUNCTION internal_roster_hash()
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT encode(
        sha256(convert_to(
            COALESCE(
                string_agg(
                    internal_field(v.matric_number) || internal_field(v.email),
                    ''
                    ORDER BY convert_to(v.matric_number, 'UTF8')
                ),
                ''
            ),
            'UTF8'
        )),
        'hex'
    )
    FROM voter v;
$$;

REVOKE EXECUTE ON FUNCTION internal_roster_hash() FROM PUBLIC;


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
              (SELECT count(*) FROM choice c WHERE c.position_id = p.id AND c.is_abstain = true) <> 1
              OR
              (SELECT count(*) FROM choice c WHERE c.position_id = p.id AND c.is_abstain = false) < 1
              OR
              EXISTS (SELECT 1 FROM choice c WHERE c.position_id = p.id AND c.label = '')
          )
    ) THEN
        RETURN 'invalid_ballot';
    END IF;

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_ballot_validation(uuid) FROM PUBLIC;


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
            SELECT id, label, is_abstain, display_order
            FROM choice
            WHERE position_id = v_pos.id
            ORDER BY display_order, id
        LOOP
            v_choice_json :=
                '{"display_order":' || v_choice.display_order::text ||
                ',"id":"' || v_choice.id::text ||
                '","is_abstain":' ||
                CASE WHEN v_choice.is_abstain THEN 'true' ELSE 'false' END ||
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

REVOKE EXECUTE ON FUNCTION internal_ballot_hash(uuid) FROM PUBLIC;

--------------------------------------------------------------------------------
-- Roster import
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_import_roster(p_admin_session_hash bytea, p_rows jsonb)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_row record;
    v_normalized jsonb := '[]'::jsonb;
    v_matric text;
    v_email text;
    v_conflicts text[];
    v_imported integer := 0;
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

    IF v_election.status <> 'draft' OR v_election.roster_frozen = true THEN
        RETURN jsonb_build_object('status', 'roster_frozen');
    END IF;

    IF p_rows IS NULL OR jsonb_typeof(p_rows) <> 'array' THEN
        RETURN jsonb_build_object('status', 'invalid_rows');
    END IF;

    FOR v_row IN SELECT value AS row_data FROM jsonb_array_elements(p_rows) LOOP
        IF jsonb_typeof(v_row.row_data) <> 'object' THEN
            RETURN jsonb_build_object('status', 'invalid_rows');
        END IF;

        v_matric := internal_normalize_matric(v_row.row_data->>'matric_number');
        v_email := internal_normalize_email(v_row.row_data->>'email');

        IF v_matric IS NULL OR v_matric = '' OR v_email IS NULL OR v_email = '' THEN
            RETURN jsonb_build_object('status', 'invalid_rows');
        END IF;

        v_normalized := v_normalized || jsonb_build_object(
            'matric_number', v_matric,
            'email', v_email
        );
    END LOOP;

    -- Lock the existing voter rows in normalized matric order before deciding.
    PERFORM id
    FROM voter
    WHERE matric_number IN (
        SELECT value->>'matric_number' FROM jsonb_array_elements(v_normalized)
    )
    ORDER BY convert_to(matric_number, 'UTF8')
    FOR UPDATE;

    WITH payload AS (
        SELECT value->>'matric_number' AS matric
        FROM jsonb_array_elements(v_normalized)
    ),
    duplicates AS (
        SELECT matric FROM payload GROUP BY matric HAVING count(*) > 1
    ),
    existing AS (
        SELECT p.matric FROM payload p JOIN voter v ON v.matric_number = p.matric
    )
    SELECT array_agg(matric ORDER BY convert_to(matric, 'UTF8'))
    INTO v_conflicts
    FROM (
        SELECT matric FROM duplicates
        UNION
        SELECT matric FROM existing
    ) conflicts;

    IF v_conflicts IS NOT NULL AND array_length(v_conflicts, 1) > 0 THEN
        SELECT count(*)::integer INTO v_voter_count FROM voter;
        RETURN jsonb_build_object(
            'status', 'conflicts',
            'imported', 0,
            'voter_count', v_voter_count,
            'conflicts', to_jsonb(v_conflicts)
        );
    END IF;

    FOR v_row IN
        SELECT value AS row_data
        FROM jsonb_array_elements(v_normalized)
        ORDER BY convert_to(value->>'matric_number', 'UTF8')
    LOOP
        INSERT INTO voter (matric_number, email)
        VALUES (v_row.row_data->>'matric_number', v_row.row_data->>'email');
        v_imported := v_imported + 1;
    END LOOP;

    SELECT count(*)::integer INTO v_voter_count FROM voter;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'import_roster',
        jsonb_build_object('imported', v_imported, 'voter_count', v_voter_count)
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'imported', v_imported,
        'voter_count', v_voter_count,
        'conflicts', '[]'::jsonb
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_import_roster(bytea, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_import_roster(bytea, jsonb) TO admin_app;

--------------------------------------------------------------------------------
-- Ballot upsert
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
    v_is_abstain boolean;
    v_abstain_count integer;
    v_named_count integer;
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

    IF p_ballot IS NULL OR jsonb_typeof(p_ballot) <> 'array' OR jsonb_array_length(p_ballot) = 0 THEN
        RETURN jsonb_build_object('status', 'invalid_ballot');
    END IF;

    FOR v_pos IN SELECT value AS row_data FROM jsonb_array_elements(p_ballot) LOOP
        IF jsonb_typeof(v_pos.row_data) <> 'object' THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;

        v_title := internal_normalize_label(v_pos.row_data->>'title');
        IF v_title IS NULL OR v_title = '' OR (v_pos.row_data->>'display_order') IS NULL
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

        v_abstain_count := 0;
        v_named_count := 0;
        v_choice_labels := '{}';
        v_choice_orders := '{}';
        v_choices := '[]'::jsonb;

        FOR v_choice IN SELECT value AS row_data FROM jsonb_array_elements(v_pos.row_data->'choices') LOOP
            IF jsonb_typeof(v_choice.row_data) <> 'object' THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;

            v_label := internal_normalize_label(v_choice.row_data->>'label');
            IF v_label IS NULL OR v_label = '' OR (v_choice.row_data->>'display_order') IS NULL
               OR (v_choice.row_data->>'display_order') !~ '^[0-9]+$'
               OR jsonb_typeof(v_choice.row_data->'is_abstain') <> 'boolean' THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;
            v_choice_order := (v_choice.row_data->>'display_order')::integer;
            v_is_abstain := (v_choice.row_data->>'is_abstain')::boolean;

            IF v_choice_order = ANY(v_choice_orders) OR v_label = ANY(v_choice_labels) THEN
                RETURN jsonb_build_object('status', 'invalid_ballot');
            END IF;

            IF v_is_abstain THEN
                v_abstain_count := v_abstain_count + 1;
            ELSE
                v_named_count := v_named_count + 1;
            END IF;

            v_choice_labels := array_append(v_choice_labels, v_label);
            v_choice_orders := array_append(v_choice_orders, v_choice_order);
            v_choices := v_choices || jsonb_build_object(
                'label', v_label,
                'is_abstain', v_is_abstain,
                'display_order', v_choice_order
            );
        END LOOP;

        IF v_abstain_count <> 1 OR v_named_count < 1 THEN
            RETURN jsonb_build_object('status', 'invalid_ballot');
        END IF;

        v_titles := array_append(v_titles, v_title);
        v_orders := array_append(v_orders, v_order);
        v_normalized := v_normalized || jsonb_build_object(
            'title', v_title,
            'display_order', v_order,
            'choices', v_choices
        );
    END LOOP;

    -- Lock existing position and choice rows once in canonical order.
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
    WHERE position_id IN (SELECT id FROM position WHERE election_id = v_election.id);
    DELETE FROM position WHERE election_id = v_election.id;

    FOR v_pos IN
        SELECT value AS row_data
        FROM jsonb_array_elements(v_normalized)
        ORDER BY (value->>'display_order')::integer
    LOOP
        INSERT INTO position (election_id, title, display_order)
        VALUES (v_election.id, v_pos.row_data->>'title', (v_pos.row_data->>'display_order')::integer)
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
                (v_choice.row_data->>'is_abstain')::boolean,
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

REVOKE EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;

--------------------------------------------------------------------------------
-- Independent freezes
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_freeze_roster(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_count integer;
    v_hash text;
    v_now timestamptz := clock_timestamp();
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
    IF v_election.roster_frozen = true THEN
        RETURN jsonb_build_object('status', 'already_frozen');
    END IF;

    PERFORM id FROM voter ORDER BY convert_to(matric_number, 'UTF8') FOR UPDATE;

    SELECT count(*)::integer INTO v_count FROM voter;
    IF v_count = 0 THEN
        RETURN jsonb_build_object('status', 'empty_roster');
    END IF;

    v_hash := internal_roster_hash();

    UPDATE election
    SET roster_frozen = true,
        roster_hash = v_hash,
        frozen_at = v_now,
        initial_voter_count = v_count,
        voter_count = v_count
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'freeze_roster',
        jsonb_build_object(
            'roster_hash', v_hash,
            'initial_voter_count', v_count
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'roster_hash', v_hash,
        'initial_voter_count', v_count,
        'voter_count', v_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_freeze_roster(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_freeze_roster(bytea) TO admin_app;


CREATE OR REPLACE FUNCTION admin_freeze_ballot(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_validation text;
    v_hash text;
    v_position_count integer;
    v_now timestamptz := clock_timestamp();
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
    IF v_election.ballot_frozen = true THEN
        RETURN jsonb_build_object('status', 'already_frozen');
    END IF;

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

    v_validation := internal_ballot_validation(v_election.id);
    IF v_validation <> 'ok' THEN
        RETURN jsonb_build_object('status', v_validation);
    END IF;

    SELECT count(*)::integer INTO v_position_count
    FROM position WHERE election_id = v_election.id;

    v_hash := internal_ballot_hash(v_election.id);

    UPDATE election
    SET ballot_frozen = true,
        ballot_hash = v_hash,
        frozen_ballot_at = v_now
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'freeze_ballot',
        jsonb_build_object(
            'ballot_hash', v_hash,
            'position_count', v_position_count
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'ballot_hash', v_hash,
        'position_count', v_position_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_freeze_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_freeze_ballot(bytea) TO admin_app;


CREATE OR REPLACE FUNCTION admin_freeze(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_validation text;
    v_roster_hash text;
    v_ballot_hash text;
    v_voter_count integer;
    v_position_count integer;
    v_now timestamptz := clock_timestamp();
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
    IF v_election.roster_frozen = true OR v_election.ballot_frozen = true THEN
        RETURN jsonb_build_object('status', 'already_frozen');
    END IF;

    -- Acquire the union of locks once, in fixed order.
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

    PERFORM id FROM voter ORDER BY convert_to(matric_number, 'UTF8') FOR UPDATE;

    SELECT count(*)::integer INTO v_voter_count FROM voter;
    IF v_voter_count = 0 THEN
        RETURN jsonb_build_object('status', 'empty_roster');
    END IF;

    v_validation := internal_ballot_validation(v_election.id);
    IF v_validation <> 'ok' THEN
        RETURN jsonb_build_object('status', v_validation);
    END IF;

    SELECT count(*)::integer INTO v_position_count
    FROM position WHERE election_id = v_election.id;

    v_roster_hash := internal_roster_hash();
    v_ballot_hash := internal_ballot_hash(v_election.id);

    UPDATE election
    SET roster_frozen = true,
        ballot_frozen = true,
        roster_hash = v_roster_hash,
        ballot_hash = v_ballot_hash,
        frozen_at = v_now,
        frozen_ballot_at = v_now,
        initial_voter_count = v_voter_count,
        voter_count = v_voter_count
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'freeze',
        jsonb_build_object(
            'roster_hash', v_roster_hash,
            'ballot_hash', v_ballot_hash,
            'initial_voter_count', v_voter_count,
            'position_count', v_position_count
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'roster_hash', v_roster_hash,
        'ballot_hash', v_ballot_hash,
        'initial_voter_count', v_voter_count,
        'voter_count', v_voter_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_freeze(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_freeze(bytea) TO admin_app;

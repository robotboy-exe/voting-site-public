-- db/migrations/0053_voter_names_roster.sql
-- T238: required voter.name on the roster, nameless everywhere except the voter's own
-- ballot and confirmation payloads and the temporary close addendum.
--
-- Numbered 0053 because 0052 is already taken by T169 (addition audit redaction).
-- Starting points (latest definitions before this file):
--   trg_voter_has_voted_guard 0006, admin_import_roster 0009, internal_roster_hash 0015,
--   internal_roster_additions_hash 0018, admin_add_voter 0052, internal_close_election 0043,
--   voter_ballot 0049, voter_confirmation 0041. cast_vote, voter_login, voter_results,
--   public_election_info and the snapshot functions are not touched.
-- Existing voter rows get no synthesized name: the column is added only on an empty voter
-- table, so a populated pre-production database must be rebuilt first (approved rebuild).
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Column, constraint, nullable dormant email
--------------------------------------------------------------------------------

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM voter) THEN
        RAISE EXCEPTION 'voter table is not empty: voter.name is required and is never synthesized; rebuild the pre-production database before applying 0053';
    END IF;
END;
$$;

ALTER TABLE voter ADD COLUMN name text NOT NULL;
ALTER TABLE voter ALTER COLUMN email DROP NOT NULL;

--------------------------------------------------------------------------------
-- 2. One canonical name path
--------------------------------------------------------------------------------

-- Unicode NFC after surrounding Unicode-whitespace trim; NULL when the result is empty,
-- longer than 200 characters or holds a control character. Case is preserved.
CREATE OR REPLACE FUNCTION internal_normalize_name(p_name text)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm text;
BEGIN
    IF p_name IS NULL THEN
        RETURN NULL;
    END IF;

    v_norm := normalize(internal_trim_unicode(p_name), NFC);

    IF char_length(v_norm) < 1 OR char_length(v_norm) > 200
       OR v_norm ~ '[\u0001-\u001F\u007F-\u009F  ]' THEN
        RETURN NULL;
    END IF;

    RETURN v_norm;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_normalize_name(text) FROM PUBLIC;

ALTER TABLE voter ADD CONSTRAINT voter_name_canonical CHECK (
    name IS NFC NORMALIZED
    AND char_length(name) BETWEEN 1 AND 200
    AND name !~ '[\u0001-\u001F\u007F-\u009F  ]'
    AND name = internal_trim_unicode(name)
);

--------------------------------------------------------------------------------
-- 3. Frozen-voter guard: name and email immutable after roster freeze, null-safe
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_voter_has_voted_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_roster_frozen boolean;
BEGIN
    SELECT roster_frozen INTO v_roster_frozen FROM election LIMIT 1;

    IF TG_OP = 'INSERT' THEN
        IF v_roster_frozen = true AND
           current_setting('voting.voter_addition', true) IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'voters can only be added individually after roster freeze';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF v_roster_frozen = true THEN
            IF current_setting('voting.purge_identifying_data', true) IS DISTINCT FROM 'active'
               OR session_user <> 'schema_owner' THEN
                RAISE EXCEPTION 'voter deletion after roster freeze is allowed only through the owner retention path';
            END IF;
        END IF;
        RETURN OLD;
    END IF;

    IF OLD.has_voted = true AND NEW.has_voted = false THEN
        RAISE EXCEPTION 'voter.has_voted cannot be flipped from true to false';
    END IF;
    IF OLD.id <> NEW.id OR OLD.matric_number <> NEW.matric_number THEN
        RAISE EXCEPTION 'voter identifier and matric_number are immutable';
    END IF;
    IF v_roster_frozen = true AND OLD.email IS DISTINCT FROM NEW.email THEN
        RAISE EXCEPTION 'voter.email is immutable after roster freeze';
    END IF;
    IF v_roster_frozen = true AND OLD.name IS DISTINCT FROM NEW.name THEN
        RAISE EXCEPTION 'voter.name is immutable after roster freeze';
    END IF;

    RETURN NEW;
END;
$$;

--------------------------------------------------------------------------------
-- 4. Roster hash and additions hash bind matric plus normalized name
--------------------------------------------------------------------------------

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
                    internal_field(v.matric_number) || internal_field(v.name),
                    ''
                    ORDER BY convert_to(v.matric_number, 'UTF8')
                ),
                ''
            ),
            'UTF8'
        )),
        'hex'
    )
    FROM voter v
    WHERE v.id NOT IN (
        SELECT subject_id
        FROM admin_action
        WHERE action = 'add_voter'
          AND subject_id IS NOT NULL
    );
$$;

CREATE OR REPLACE FUNCTION internal_roster_additions_hash()
RETURNS text
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_payload text := '';
    v_rec record;
BEGIN
    FOR v_rec IN
        SELECT
            v.matric_number,
            v.name,
            COALESCE(a.details->>'authorization_reference', '') AS authorization_reference,
            a.id::text AS action_id
        FROM admin_action a
        JOIN voter v ON v.id = a.subject_id
        WHERE a.action = 'add_voter'
        ORDER BY convert_to(v.matric_number, 'UTF8'), convert_to(a.id::text, 'UTF8')
    LOOP
        v_payload := v_payload ||
            internal_field(v_rec.matric_number) ||
            internal_field(v_rec.name) ||
            internal_field(v_rec.authorization_reference) ||
            internal_field(v_rec.action_id);
    END LOOP;

    RETURN encode(sha256(convert_to(v_payload, 'UTF8')), 'hex');
END;
$$;

--------------------------------------------------------------------------------
-- 5. admin_import_roster: matric plus name (body of 0009; email no longer read)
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
    v_name text;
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

        -- A non-string field is refused rather than coerced.
        IF jsonb_typeof(v_row.row_data->'matric_number') IS DISTINCT FROM 'string'
           OR jsonb_typeof(v_row.row_data->'name') IS DISTINCT FROM 'string' THEN
            RETURN jsonb_build_object('status', 'invalid_rows');
        END IF;

        v_matric := internal_normalize_matric(v_row.row_data->>'matric_number');
        v_name := internal_normalize_name(v_row.row_data->>'name');

        IF v_matric IS NULL OR v_matric = '' OR v_name IS NULL THEN
            RETURN jsonb_build_object('status', 'invalid_rows');
        END IF;

        v_normalized := v_normalized || jsonb_build_object(
            'matric_number', v_matric,
            'name', v_name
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
        INSERT INTO voter (matric_number, name)
        VALUES (v_row.row_data->>'matric_number', v_row.row_data->>'name');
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

--------------------------------------------------------------------------------
-- 6. admin_add_voter: parameter renamed p_email -> p_name. CREATE OR REPLACE cannot
--    rename a parameter, so drop and recreate with the same grants and search_path.
--    Audit linkage and details are exactly T169's (authorization reference only).
--    The response carries neither name nor email.
--------------------------------------------------------------------------------

DROP FUNCTION admin_add_voter(bytea, text, text, text);

CREATE FUNCTION admin_add_voter(
    p_admin_session_hash bytea,
    p_matric text,
    p_name text,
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
    v_name text;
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
    v_name := internal_normalize_name(p_name);
    v_reference := internal_normalize_auth_ref(p_authorization_reference);

    IF v_matric IS NULL OR v_matric = '' THEN
        RETURN jsonb_build_object('status', 'invalid_matric');
    END IF;
    IF v_name IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_name');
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

    PERFORM set_config('voting.voter_addition', 'active', true);

    INSERT INTO voter (matric_number, name, has_voted)
    VALUES (v_matric, v_name, false)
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
        jsonb_build_object('authorization_reference', v_reference)
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'voter_id', v_voter_id,
        'matric_number', v_matric,
        'voter_count', v_voter_count
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) TO admin_app;

--------------------------------------------------------------------------------
-- 7. internal_close_election (body of 0043): the temporary addendum carries name
--    where it carried email. Nothing else changes, including delivery_exceptions.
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
            'name', v.name,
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
-- 8. voter_ballot (body of 0049): voter_name on the valid voting path only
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
        )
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

--------------------------------------------------------------------------------
-- 9. voter_confirmation (body of 0041): voter_name for a completed session only
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_confirmation(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_state text;
    v_voter_id uuid;
    v_voter_name text;
BEGIN
    SELECT state, voter_id INTO v_state, v_voter_id
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_state IS NULL OR v_state <> 'complete' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    SELECT name INTO v_voter_name FROM voter WHERE id = v_voter_id;

    RETURN jsonb_build_object('status', 'ok', 'voter_name', v_voter_name);
END;
$$;

-- db/migrations/0018_close_reconciliation.sql
-- T122: canonical close-time additions reconciliation and additions hash.
-- Replaces internal_close_election with the atomic additions hash calculation,
-- close admin_action, and temporary reconciliation addendum creation.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Helper function to compute canonical roster additions hash
--------------------------------------------------------------------------------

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
            v.email,
            COALESCE(a.details->>'authorization_reference', '') AS authorization_reference,
            a.id::text AS action_id
        FROM admin_action a
        JOIN voter v ON v.id = a.subject_id
        WHERE a.action = 'add_voter'
        ORDER BY convert_to(v.matric_number, 'UTF8'), convert_to(a.id::text, 'UTF8')
    LOOP
        v_payload := v_payload ||
            internal_field(v_rec.matric_number) ||
            internal_field(v_rec.email) ||
            internal_field(v_rec.authorization_reference) ||
            internal_field(v_rec.action_id);
    END LOOP;

    RETURN encode(sha256(convert_to(v_payload, 'UTF8')), 'hex');
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_roster_additions_hash() FROM PUBLIC;

--------------------------------------------------------------------------------
-- 2. Canonical internal_close_election with additions hash & addendum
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
       (v_election.grace_minutes || ' minutes')::interval THEN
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

REVOKE EXECUTE ON FUNCTION internal_close_election(text, text) FROM PUBLIC;

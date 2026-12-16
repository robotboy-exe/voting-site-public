-- db/migrations/0015_admin_status_functions.sql
-- T035: public election info with state-dependent fields, admin dashboard status,
-- admin turnout, and admin list actions.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 0. Roster hash helper (initial voters only, excluding post-freeze additions)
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
    FROM voter v
    WHERE v.id NOT IN (
        SELECT subject_id
        FROM admin_action
        WHERE action = 'add_voter'
          AND subject_id IS NOT NULL
    );
$$;

REVOKE EXECUTE ON FUNCTION internal_roster_hash() FROM PUBLIC;

--------------------------------------------------------------------------------
-- 1. Public election info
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

    -- Base public fields available in all states
    v_info := jsonb_build_object(
        'name', v_election.name,
        'status', v_election.status,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'opens_at', v_election.opens_at,
        'window_minutes', v_election.window_minutes,
        'grace_minutes', v_election.grace_minutes,
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen,
        'server_time', clock_timestamp()
    );

    -- Published hashes and counts from roster-freeze commit onward
    IF v_election.roster_frozen = true THEN
        v_info := v_info || jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'post_freeze_additions_count', COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
        );
    END IF;

    -- Published closing times and ballot hash only once open commits
    IF v_election.status IN ('open', 'closed') THEN
        v_info := v_info || jsonb_build_object(
            'closes_at', v_election.closes_at,
            'published_closes_at', v_election.published_closes_at,
            'published_window_minutes', v_election.published_window_minutes,
            'published_at', v_election.published_at,
            'ballot_hash', v_election.ballot_hash
        );
    END IF;

    -- Finalized additions hash only once closed commits
    IF v_election.status = 'closed' THEN
        v_info := v_info || jsonb_build_object(
            'roster_additions_hash', v_election.roster_additions_hash
        );
    END IF;

    RETURN v_info;
END;
$$;

REVOKE EXECUTE ON FUNCTION public_election_info() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app, admin_app, reporting;

--------------------------------------------------------------------------------
-- 2. Admin dashboard status
--------------------------------------------------------------------------------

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

REVOKE EXECUTE ON FUNCTION admin_status(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_status(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 3. Admin turnout (live turnout metrics for dashboard)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_turnout(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_turnout jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    v_turnout := internal_turnout();

    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'server_time', clock_timestamp()
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_turnout(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_turnout(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 4. Admin list actions (audit log read)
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
            'subject_id', a.subject_id,
            'details', a.details,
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

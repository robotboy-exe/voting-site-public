-- db/migrations/0013_lifecycle_functions.sql
-- T033: election schedule, open lifecycle base, extend, and close.
-- The complete opening gate is forward-owned by T120 (0014_opening_gate.sql);
-- the close-time additions hash/addendum is forward-owned by T122
-- (0018_close_reconciliation.sql). This migration keeps the base lifecycle.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- Internal close path. The caller must already hold the singleton election
-- row FOR UPDATE. It performs the time gate, the append-only close action and
-- the closed status transition in one transaction.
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

    UPDATE election
    SET status = 'closed',
        closed_at = v_now
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        v_actor,
        'close',
        jsonb_build_object(
            'closed_at', v_now,
            'reason', NULLIF(btrim(COALESCE(p_reason, '')), '')
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'closed_at', v_now
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_close_election(text, text) FROM PUBLIC;

--------------------------------------------------------------------------------
-- Schedule (draft only)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_set_schedule(
    p_admin_session_hash bytea,
    p_scheduled_opens_at timestamptz,
    p_window_minutes integer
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
    v_scheduled_closes_at timestamptz;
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

    IF p_scheduled_opens_at IS NULL
       OR p_scheduled_opens_at <= v_now
       OR p_window_minutes IS NULL
       OR p_window_minutes <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_schedule');
    END IF;

    v_scheduled_closes_at :=
        p_scheduled_opens_at + (p_window_minutes || ' minutes')::interval;

    UPDATE election
    SET scheduled_opens_at = p_scheduled_opens_at,
        window_minutes = p_window_minutes
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'schedule',
        jsonb_build_object(
            'old', jsonb_build_object(
                'scheduled_opens_at', v_election.scheduled_opens_at,
                'window_minutes', v_election.window_minutes
            ),
            'new', jsonb_build_object(
                'scheduled_opens_at', p_scheduled_opens_at,
                'window_minutes', p_window_minutes
            )
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'scheduled_opens_at', p_scheduled_opens_at,
        'window_minutes', p_window_minutes,
        'scheduled_closes_at', v_scheduled_closes_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) TO admin_app;

--------------------------------------------------------------------------------
-- Open lifecycle base. T120 replaces this function with the canonical
-- database opening gate in 0014_opening_gate.sql.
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

    IF v_now < v_election.scheduled_opens_at THEN
        RETURN jsonb_build_object('status', 'not_open_yet');
    END IF;

    v_closes_at :=
        v_election.scheduled_opens_at +
        (v_election.window_minutes || ' minutes')::interval;

    UPDATE election
    SET status = 'open',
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
            'opens_at', v_now,
            'closes_at', v_closes_at,
            'window_minutes', v_election.window_minutes
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'opens_at', v_now,
        'closes_at', v_closes_at,
        'hashes', jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_election.ballot_hash
        )
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_open_election(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- Extend (open only, before T, later only, reason required)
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
            'reason', v_reason,
            'action_at', v_now
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'closes_at', p_new_closes_at,
        'window_minutes', v_window_minutes
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text) TO admin_app;

--------------------------------------------------------------------------------
-- Scheduler close (close_role only)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION close_election(p_actor text)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    RETURN internal_close_election(COALESCE(p_actor, 'scheduler'), NULL);
END;
$$;

REVOKE EXECUTE ON FUNCTION close_election(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION close_election(text) TO close_role;

--------------------------------------------------------------------------------
-- Chairman recovery close (admin_app only)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_close_election(
    p_admin_session_hash bytea,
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
    v_reason text;
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'already_closed');
    END IF;

    v_reason := btrim(COALESCE(p_reason, ''));
    IF v_reason = '' THEN
        RETURN jsonb_build_object('status', 'reason_required');
    END IF;

    RETURN internal_close_election('chairman', v_reason);
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_close_election(bytea, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_close_election(bytea, text) TO admin_app;

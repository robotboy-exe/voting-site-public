-- db/migrations/0057_actual_open_window.sql
-- T302: the configured voting window starts when the manual Open action succeeds.
-- The scheduled opening remains a not-before gate, but no closing instant exists
-- until opening. Existing open and closed rows are not rewritten.
-- New Open actions carry their timing rule in the append-only audit row, so
-- reconciliation can preserve the rule used by an in-flight pre-0057 Open too.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Election guard: a new open row must bind the window to actual opens_at
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_election_state_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_setting_write text;
BEGIN
    IF OLD.status = 'draft' AND NEW.status NOT IN ('draft', 'open') THEN
        RAISE EXCEPTION 'Invalid election status transition from draft to %', NEW.status;
    ELSIF OLD.status = 'open' AND NEW.status NOT IN ('open', 'closed') THEN
        RAISE EXCEPTION 'Invalid election status transition from open to %', NEW.status;
    ELSIF OLD.status = 'closed' AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'Closed election cannot transition back to %', NEW.status;
    END IF;

    IF OLD.status = 'draft' AND NEW.status = 'open' THEN
        IF NEW.roster_frozen IS NOT TRUE THEN
            RAISE EXCEPTION 'Election cannot open without a frozen roster';
        END IF;
        IF NEW.initial_voter_count IS NULL OR NEW.initial_voter_count <= 0 THEN
            RAISE EXCEPTION 'Election cannot open without an immutable initial voter count';
        END IF;
        IF NEW.roster_hash IS NULL OR NEW.roster_hash !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION 'Election cannot open without a canonical roster hash';
        END IF;
        IF NEW.ballot_frozen IS NOT TRUE THEN
            RAISE EXCEPTION 'Election cannot open without a frozen ballot';
        END IF;
        IF NEW.ballot_hash IS NULL OR NEW.ballot_hash !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION 'Election cannot open without a canonical ballot hash';
        END IF;
        IF NEW.frozen_ballot_at IS NULL THEN
            RAISE EXCEPTION 'Election cannot open without a ballot freeze timestamp';
        END IF;
        IF NEW.opens_at IS NULL OR NEW.closes_at IS NULL OR NEW.published_at IS NULL
           OR NEW.published_closes_at IS NULL OR NEW.published_window_minutes IS NULL THEN
            RAISE EXCEPTION 'Election cannot open without published opening time and window';
        END IF;
        IF NEW.scheduled_opens_at > clock_timestamp()
           OR NEW.opens_at < NEW.scheduled_opens_at
           OR NEW.opens_at > clock_timestamp() THEN
            RAISE EXCEPTION 'Election cannot open before the announced opening time';
        END IF;
        IF NEW.scheduled_opens_at IS DISTINCT FROM OLD.scheduled_opens_at
           OR NEW.window_minutes IS DISTINCT FROM OLD.window_minutes
           OR NEW.session_minutes IS DISTINCT FROM OLD.session_minutes THEN
            RAISE EXCEPTION 'Election timing settings must be fixed before opening';
        END IF;
        IF NEW.closes_at IS DISTINCT FROM
               NEW.opens_at + (NEW.window_minutes || ' minutes')::interval
           OR NEW.published_closes_at IS DISTINCT FROM NEW.closes_at
           OR NEW.published_window_minutes IS DISTINCT FROM NEW.window_minutes
           OR NEW.published_at IS DISTINCT FROM NEW.opens_at THEN
            RAISE EXCEPTION 'Election opening times must use the full window from the actual opening';
        END IF;
        IF internal_roster_hash() IS DISTINCT FROM NEW.roster_hash THEN
            RAISE EXCEPTION 'Election cannot open with a roster hash that does not match the frozen roster';
        END IF;
        IF internal_ballot_hash(NEW.id) IS DISTINCT FROM NEW.ballot_hash THEN
            RAISE EXCEPTION 'Election cannot open with a ballot hash that does not match the frozen ballot';
        END IF;
        IF EXISTS (SELECT 1 FROM voter WHERE has_voted = true)
           OR EXISTS (SELECT 1 FROM selection WHERE election_id = NEW.id) THEN
            RAISE EXCEPTION 'Election cannot open with an existing vote or ballot row';
        END IF;
    END IF;

    IF OLD.roster_frozen = true AND NEW.roster_frozen = false THEN
        RAISE EXCEPTION 'election.roster_frozen cannot be cleared';
    END IF;
    IF OLD.ballot_frozen = true AND NEW.ballot_frozen = false THEN
        RAISE EXCEPTION 'election.ballot_frozen cannot be cleared';
    END IF;

    IF OLD.roster_hash IS NOT NULL AND NEW.roster_hash IS DISTINCT FROM OLD.roster_hash THEN
        RAISE EXCEPTION 'election.roster_hash is immutable once set';
    END IF;
    IF OLD.ballot_hash IS NOT NULL AND NEW.ballot_hash IS DISTINCT FROM OLD.ballot_hash THEN
        RAISE EXCEPTION 'election.ballot_hash is immutable once set';
    END IF;
    IF OLD.roster_additions_hash IS NOT NULL AND
       NEW.roster_additions_hash IS DISTINCT FROM OLD.roster_additions_hash THEN
        RAISE EXCEPTION 'election.roster_additions_hash is immutable once set';
    END IF;
    IF OLD.frozen_at IS NOT NULL AND NEW.frozen_at IS DISTINCT FROM OLD.frozen_at THEN
        RAISE EXCEPTION 'election.frozen_at is immutable once set';
    END IF;
    IF OLD.frozen_ballot_at IS NOT NULL AND
       NEW.frozen_ballot_at IS DISTINCT FROM OLD.frozen_ballot_at THEN
        RAISE EXCEPTION 'election.frozen_ballot_at is immutable once set';
    END IF;
    IF OLD.initial_voter_count IS NOT NULL AND
       NEW.initial_voter_count IS DISTINCT FROM OLD.initial_voter_count THEN
        RAISE EXCEPTION 'election.initial_voter_count is immutable once set';
    END IF;
    IF OLD.opens_at IS NOT NULL AND NEW.opens_at IS DISTINCT FROM OLD.opens_at THEN
        RAISE EXCEPTION 'election.opens_at is immutable once set';
    END IF;
    IF OLD.closed_at IS NOT NULL AND NEW.closed_at IS DISTINCT FROM OLD.closed_at THEN
        RAISE EXCEPTION 'election.closed_at is immutable once set';
    END IF;
    IF OLD.published_at IS NOT NULL AND NEW.published_at IS DISTINCT FROM OLD.published_at THEN
        RAISE EXCEPTION 'election.published_at is immutable once set';
    END IF;

    IF NEW.roster_additions_hash IS NOT NULL AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'election.roster_additions_hash can only be set by close';
    END IF;

    IF OLD.roster_frozen = true AND NEW.voter_count IS DISTINCT FROM OLD.voter_count THEN
        IF NEW.voter_count IS NULL OR NEW.voter_count <> OLD.voter_count + 1 THEN
            RAISE EXCEPTION 'election.voter_count may only increase by exactly one after roster freeze';
        END IF;
        IF current_setting('voting.voter_addition', true) IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'election.voter_count can only change through admin_add_voter';
        END IF;
    END IF;

    IF OLD.status <> 'draft' THEN
        v_setting_write := COALESCE(current_setting('voting.setting_write', true), '');

        IF OLD.session_minutes <> NEW.session_minutes OR
           OLD.max_wrong_attempts <> NEW.max_wrong_attempts OR
           OLD.cooldown_minutes <> NEW.cooldown_minutes OR
           OLD.helpdesk_code_minutes <> NEW.helpdesk_code_minutes OR
           OLD.admin_idle_minutes <> NEW.admin_idle_minutes OR
           OLD.step_up_minutes <> NEW.step_up_minutes OR
           OLD.dispute_window_days <> NEW.dispute_window_days OR
           OLD.scheduled_opens_at <> NEW.scheduled_opens_at OR
           OLD.turnout_audience IS DISTINCT FROM NEW.turnout_audience OR
           OLD.results_audience IS DISTINCT FROM NEW.results_audience THEN
            RAISE EXCEPTION 'Election settings cannot be modified after leaving draft';
        END IF;

        IF OLD.daily_send_cap <> NEW.daily_send_cap THEN
            IF v_setting_write <> 'cap' THEN
                RAISE EXCEPTION 'daily_send_cap can only be modified via admin_reset_daily_cap';
            END IF;
        END IF;

        IF (OLD.closes_at IS DISTINCT FROM NEW.closes_at OR
            OLD.window_minutes <> NEW.window_minutes OR
            OLD.published_closes_at IS DISTINCT FROM NEW.published_closes_at OR
            OLD.published_window_minutes IS DISTINCT FROM NEW.published_window_minutes) AND
           NEW.status = OLD.status THEN
            IF v_setting_write <> 'extend' THEN
                RAISE EXCEPTION 'closes_at and window_minutes can only be modified via admin_extend_election';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$$;

REVOKE EXECUTE ON FUNCTION trg_election_state_guard()
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

--------------------------------------------------------------------------------
-- 2. Draft schedule: save only a not-before time and duration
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
    v_now timestamptz;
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

    v_now := clock_timestamp();

    IF p_scheduled_opens_at IS NULL
       OR p_scheduled_opens_at <= v_now
       OR p_window_minutes IS NULL
       OR p_window_minutes <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_schedule');
    END IF;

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
                'window_minutes', p_window_minutes,
                'grace_minutes', v_election.session_minutes
            )
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'scheduled_opens_at', p_scheduled_opens_at,
        'window_minutes', p_window_minutes,
        'grace_minutes', v_election.session_minutes
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) TO admin_app;

--------------------------------------------------------------------------------
-- 3. Open: retain the scheduled gate, then start the full window now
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
    v_now timestamptz;
    v_opened_at timestamptz;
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

    v_now := clock_timestamp();

    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;
    IF v_election.initial_voter_count IS NULL
       OR v_election.initial_voter_count <= 0
       OR v_election.roster_hash IS NULL
       OR v_election.roster_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('status', 'invalid_roster_hash');
    END IF;

    IF v_now < v_election.scheduled_opens_at THEN
        RETURN jsonb_build_object('status', 'not_open_yet');
    END IF;

    SELECT count(*)::integer INTO v_voted_count
    FROM voter WHERE has_voted = true;
    SELECT count(*)::integer INTO v_ballot_row_count
    FROM selection WHERE election_id = v_election.id;
    IF v_voted_count <> 0 OR v_ballot_row_count <> 0 THEN
        RETURN jsonb_build_object('status', 'invalid_state');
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

    -- Capture one database-clock value immediately before the opening write. The
    -- stored value is the canonical actual opening for every later calculation.
    v_opened_at := clock_timestamp();
    v_closes_at := v_opened_at + (v_election.window_minutes || ' minutes')::interval;

    UPDATE election
    SET status = 'open',
        ballot_frozen = true,
        ballot_hash = v_ballot_hash,
        frozen_ballot_at = COALESCE(v_election.frozen_ballot_at, v_opened_at),
        opens_at = v_opened_at,
        closes_at = v_closes_at,
        published_closes_at = v_closes_at,
        published_window_minutes = v_election.window_minutes,
        published_at = v_opened_at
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
            'opens_at', v_opened_at,
            'closes_at', v_closes_at,
            'timing_rule', 'actual_open',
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
        'opens_at', v_opened_at,
        'closes_at', v_closes_at,
        'window_minutes', v_election.window_minutes,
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

REVOKE EXECUTE ON FUNCTION admin_open_election(bytea)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 4. Extend: recompute total duration from immutable actual opens_at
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
    v_now timestamptz;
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

    -- Read time after the election-row wait. A request that began before T but
    -- acquired the lock after T must not extend the election.
    v_now := clock_timestamp();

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
        ceil(EXTRACT(EPOCH FROM (p_new_closes_at - v_election.opens_at)) / 60.0)::integer;
    IF v_election.opens_at IS NULL OR v_window_minutes IS NULL OR v_window_minutes <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_new_closes_at');
    END IF;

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
            'timing_rule', 'actual_open',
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

REVOKE EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text) TO admin_app;

--------------------------------------------------------------------------------
-- 5. Read models: no absolute closing time exists before opening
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
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen,
        'server_time', clock_timestamp()
    );

    IF v_election.roster_frozen = true THEN
        v_info := v_info || jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'post_freeze_additions_count',
                COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
        );
    END IF;

    IF v_election.status IN ('open', 'closed') THEN
        v_info := v_info || jsonb_build_object(
            'closes_at', v_election.closes_at,
            'published_closes_at', v_election.published_closes_at,
            'published_window_minutes', v_election.published_window_minutes,
            'automatic_close_at',
                v_election.closes_at + (v_election.session_minutes || ' minutes')::interval,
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

REVOKE EXECUTE ON FUNCTION public_election_info()
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app, admin_app;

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
        'opens_at', v_election.opens_at,
        'closes_at', v_election.closes_at,
        'window_minutes', v_election.window_minutes,
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.session_minutes,
        'automatic_close_at', CASE WHEN v_election.closes_at IS NULL THEN NULL ELSE
            v_election.closes_at + (v_election.session_minutes || ' minutes')::interval END,
        'published_closes_at', v_election.published_closes_at,
        'published_window_minutes', v_election.published_window_minutes,
        'initial_voter_count', v_election.initial_voter_count,
        'voter_count', v_election.voter_count,
        'registered', (v_turnout->>'registered')::integer,
        'voted', (v_turnout->>'voted')::integer,
        'turnout_percent', v_turnout->'turnout_percent',
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN
                COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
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

REVOKE EXECUTE ON FUNCTION admin_status(bytea)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_status(bytea) TO admin_app;

CREATE OR REPLACE FUNCTION admin_get_settings(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_election election%ROWTYPE;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_status', v_election.status,
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.grace_minutes,
        'max_wrong_attempts', v_election.max_wrong_attempts,
        'cooldown_minutes', v_election.cooldown_minutes,
        'helpdesk_code_minutes', v_election.helpdesk_code_minutes,
        'admin_idle_minutes', v_election.admin_idle_minutes,
        'step_up_minutes', v_election.step_up_minutes,
        'dispute_window_days', v_election.dispute_window_days,
        'daily_send_cap', v_election.daily_send_cap,
        'turnout_audience', v_election.turnout_audience,
        'results_audience', v_election.results_audience,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'opens_at', v_election.opens_at,
        'closes_at', v_election.closes_at,
        'window_minutes', v_election.window_minutes,
        'automatic_close_at', CASE WHEN v_election.closes_at IS NULL THEN NULL ELSE
            v_election.closes_at + (v_election.session_minutes || ' minutes')::interval END,
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_get_settings(bytea)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
GRANT EXECUTE ON FUNCTION admin_get_settings(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 6. Reconciliation: the published duration begins at actual opens_at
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
    v_positions jsonb;
    v_duplicate_rows integer;
    v_no_invalid_choice boolean;
    v_additions_actions integer;
    v_assertions jsonb;
    v_failed jsonb;
    v_legacy_scheduled_open boolean;
BEGIN
    SELECT * INTO v_election FROM election WHERE id = p_election_id;

    -- 0057 marks new Open and Extend actions in the same transaction as their
    -- timing write. A legacy row remains on its old rule until a marked extend.
    SELECT count(*) FILTER (WHERE action = 'open') = 1
           AND count(*) FILTER (
               WHERE action = 'open' AND NOT (details ? 'timing_rule')
           ) = 1
           AND count(*) FILTER (
               WHERE action = 'extend' AND details->>'timing_rule' = 'actual_open'
           ) = 0
    INTO v_legacy_scheduled_open
    FROM admin_action
    WHERE action IN ('open', 'extend');

    SELECT count(*)::integer INTO v_voted
    FROM voter WHERE has_voted = true;

    SELECT COALESCE(jsonb_agg(
               jsonb_build_object(
                   'position_id', pc.position_id,
                   'title', pc.title,
                   'display_order', pc.display_order,
                   'ballot_rows', pc.row_count,
                   'equals_voted', pc.row_count = v_voted
               )
               ORDER BY pc.display_order, pc.position_id
           ), '[]'::jsonb),
           COALESCE(sum(GREATEST(pc.row_count - v_voted, 0)), 0)::integer
    INTO v_positions, v_duplicate_rows
    FROM (
        SELECT p.id AS position_id, p.title, p.display_order,
               count(s.id)::integer AS row_count
        FROM position p
        LEFT JOIN selection s ON s.position_id = p.id AND s.election_id = p_election_id
        WHERE p.election_id = p_election_id
        GROUP BY p.id, p.title, p.display_order
    ) pc;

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

    SELECT count(*)::integer INTO v_additions_actions
    FROM admin_action WHERE action = 'add_voter';

    v_assertions := jsonb_build_object(
        'ballot_rows_per_position_equal_voted',
            COALESCE(NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements(v_positions) e
                WHERE (e->>'equals_voted')::boolean = false
            ), true),
        'no_duplicate_ballot_rows', (v_duplicate_rows = 0),
        'no_invalid_choice', v_no_invalid_choice,
        'voted_not_exceeding_registered', (v_voted <= v_election.voter_count),
        'published_closes_at_equals_close',
            COALESCE(v_election.published_closes_at = v_election.closes_at, false),
        'published_window_equals_close',
            COALESCE(
                v_election.published_window_minutes = v_election.window_minutes
                AND (
                    v_election.window_minutes = ceil(
                        EXTRACT(EPOCH FROM (v_election.closes_at - v_election.opens_at)) / 60.0
                    )::integer
                    OR (
                        v_legacy_scheduled_open
                        AND v_election.window_minutes = ceil(
                            EXTRACT(EPOCH FROM (
                                v_election.closes_at - v_election.scheduled_opens_at
                            )) / 60.0
                        )::integer
                    )
                ),
                false
            ),
        'derived_grace_equals_session_window',
            COALESCE(v_election.grace_minutes = v_election.session_minutes, false),
        'closed_at_or_after_t_plus_session',
            COALESCE(v_election.closed_at >= v_election.closes_at +
                (v_election.session_minutes || ' minutes')::interval, false),
        'additions_count_matches_actions',
            (CASE WHEN v_election.roster_frozen
                  THEN COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
                  ELSE 0 END) = v_additions_actions,
        'additions_hash_matches_recomputed',
            COALESCE(v_election.roster_additions_hash = internal_roster_additions_hash(), false)
    );

    SELECT COALESCE(jsonb_agg(e.key ORDER BY e.key), '[]'::jsonb)
    INTO v_failed
    FROM jsonb_each(v_assertions) e
    WHERE e.value <> 'true'::jsonb;

    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_election.voter_count,
        'initial_voter_count', v_election.initial_voter_count,
        'post_freeze_additions_count', CASE
            WHEN v_election.roster_frozen THEN
                COALESCE(v_election.voter_count - v_election.initial_voter_count, 0)
            ELSE 0
        END,
        'voted', v_voted,
        'positions', v_positions,
        'duplicate_ballot_rows_found', v_duplicate_rows,
        'admin_actions_count', (SELECT count(*)::integer FROM admin_action),
        'admin_access', jsonb_build_object(
            'sessions_started', (SELECT count(*)::integer FROM admin_session),
            'step_up_sessions',
                (SELECT count(*)::integer FROM admin_session WHERE step_up_at IS NOT NULL),
            'actions_by_actor', COALESCE((
                SELECT jsonb_object_agg(t.actor, t.n)
                FROM (SELECT actor, count(*)::integer AS n FROM admin_action GROUP BY actor) t
            ), '{}'::jsonb),
            'actions_by_type', COALESCE((
                SELECT jsonb_object_agg(t.action, t.n)
                FROM (SELECT action, count(*)::integer AS n FROM admin_action GROUP BY action) t
            ), '{}'::jsonb)
        ),
        'roster_hash', v_election.roster_hash,
        'ballot_hash', v_election.ballot_hash,
        'roster_additions_hash', v_election.roster_additions_hash,
        'discrepancy_count', jsonb_array_length(v_failed),
        'discrepancies', v_failed
    ) || v_assertions;
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_compute_reconciliation(uuid)
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

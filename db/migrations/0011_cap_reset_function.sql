-- db/migrations/0011_cap_reset_function.sql
-- T034: authenticated live daily-cap reset.
-- Created by schema_owner.

CREATE OR REPLACE FUNCTION admin_reset_daily_cap(p_admin_session_hash bytea, p_cap integer)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_check jsonb;
    v_old_cap integer;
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
        RETURN jsonb_build_object('status', 'election_closed');
    END IF;

    IF p_cap IS NULL OR p_cap < 1 OR p_cap > 300 THEN
        RETURN jsonb_build_object('status', 'invalid_cap');
    END IF;

    v_old_cap := v_election.daily_send_cap;

    -- The election trigger permits only this transaction-local cap path while live.
    PERFORM set_config('voting.setting_write', 'cap', true);

    UPDATE election
    SET daily_send_cap = p_cap
    WHERE id = v_election.id;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'cap_reset',
        jsonb_build_object('old_cap', v_old_cap, 'new_cap', p_cap)
    );

    RETURN jsonb_build_object('status', 'ok', 'cap', p_cap);
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_reset_daily_cap(bytea, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_reset_daily_cap(bytea, integer) TO admin_app;


--------------------------------------------------------------------------------
-- T034 also closes the NULL-comparison hole in the live settings guard so the
-- cap exception is the only permitted live write. Forward replacement of the
-- T123 trigger function; migration 0006 is left untouched.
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
    -- Only allow transitions: draft -> open -> closed
    IF OLD.status = 'draft' AND NEW.status NOT IN ('draft', 'open') THEN
        RAISE EXCEPTION 'Invalid election status transition from draft to %', NEW.status;
    ELSIF OLD.status = 'open' AND NEW.status NOT IN ('open', 'closed') THEN
        RAISE EXCEPTION 'Invalid election status transition from open to %', NEW.status;
    ELSIF OLD.status = 'closed' AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'Closed election cannot transition back to %', NEW.status;
    END IF;

    -- Freezes are one-way.
    IF OLD.roster_frozen = true AND NEW.roster_frozen = false THEN
        RAISE EXCEPTION 'election.roster_frozen cannot be cleared';
    END IF;
    IF OLD.ballot_frozen = true AND NEW.ballot_frozen = false THEN
        RAISE EXCEPTION 'election.ballot_frozen cannot be cleared';
    END IF;

    -- Frozen hashes, timestamps and the initial count are immutable once set.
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

    -- The additions hash exists only for a closed election.
    IF NEW.roster_additions_hash IS NOT NULL AND NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'election.roster_additions_hash can only be set by close';
    END IF;

    -- After roster freeze, voter_count can only move by +1 through the
    -- transaction-local admin_add_voter flag. It never decreases or resets.
    IF OLD.roster_frozen = true AND NEW.voter_count IS DISTINCT FROM OLD.voter_count THEN
        IF NEW.voter_count IS NULL OR NEW.voter_count <> OLD.voter_count + 1 THEN
            RAISE EXCEPTION 'election.voter_count may only increase by exactly one after roster freeze';
        END IF;
        IF current_setting('voting.voter_addition', true) IS DISTINCT FROM 'active' THEN
            RAISE EXCEPTION 'election.voter_count can only change through admin_add_voter';
        END IF;
    END IF;

    -- Settings protection when not in draft.
    IF OLD.status <> 'draft' THEN
        v_setting_write := COALESCE(current_setting('voting.setting_write', true), '');

        IF OLD.session_minutes <> NEW.session_minutes OR
           OLD.grace_minutes <> NEW.grace_minutes OR
           OLD.max_wrong_attempts <> NEW.max_wrong_attempts OR
           OLD.cooldown_minutes <> NEW.cooldown_minutes OR
           OLD.helpdesk_code_minutes <> NEW.helpdesk_code_minutes OR
           OLD.admin_idle_minutes <> NEW.admin_idle_minutes OR
           OLD.step_up_minutes <> NEW.step_up_minutes OR
           OLD.dispute_window_days <> NEW.dispute_window_days OR
           OLD.scheduled_opens_at <> NEW.scheduled_opens_at THEN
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


REVOKE EXECUTE ON FUNCTION trg_election_state_guard() FROM PUBLIC;

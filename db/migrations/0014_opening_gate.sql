-- db/migrations/0014_opening_gate.sql
-- T120: canonical database opening gate.
-- Forward-replaces the T033 base admin_open_election and the election state
-- trigger so a draft election can only become open with both freezes, valid
-- immutable hashes, a reached announced opening time and a zero-vote state.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Canonical opening function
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

    -- Roster freeze gate: the count and hash must be present and canonical.
    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;
    IF v_election.initial_voter_count IS NULL
       OR v_election.initial_voter_count <= 0
       OR v_election.roster_hash IS NULL
       OR v_election.roster_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('status', 'invalid_roster_hash');
    END IF;

    -- The announced opening time must have been reached.
    IF v_now < v_election.scheduled_opens_at THEN
        RETURN jsonb_build_object('status', 'not_open_yet');
    END IF;

    -- An election opens with a zero report: no voter may already be marked and
    -- no ballot row may exist.
    SELECT count(*)::integer INTO v_voted_count
    FROM voter WHERE has_voted = true;
    SELECT count(*)::integer INTO v_ballot_row_count
    FROM selection WHERE election_id = v_election.id;
    IF v_voted_count <> 0 OR v_ballot_row_count <> 0 THEN
        RETURN jsonb_build_object('status', 'invalid_state');
    END IF;

    -- Lock positions then choices in canonical order before validating or
    -- recomputing the ballot hash.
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

    v_closes_at :=
        v_election.scheduled_opens_at +
        (v_election.window_minutes || ' minutes')::interval;

    UPDATE election
    SET status = 'open',
        ballot_frozen = true,
        ballot_hash = v_ballot_hash,
        frozen_ballot_at = COALESCE(v_election.frozen_ballot_at, v_now),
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
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash,
            'initial_voter_count', v_election.initial_voter_count,
            'voter_count', v_election.voter_count,
            'opens_at', v_now,
            'closes_at', v_closes_at,
            'window_minutes', v_election.window_minutes,
            'voted', 0,
            'ballot_rows', 0
        )
    );

    RETURN jsonb_build_object(
        'status', 'ok',
        'opens_at', v_now,
        'closes_at', v_closes_at,
        'hashes', jsonb_build_object(
            'roster_hash', v_election.roster_hash,
            'ballot_hash', v_ballot_hash
        )
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_open_election(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 2. State trigger: reject a direct draft -> open bypass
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

    -- The database opening gate: a direct draft -> open update must satisfy
    -- every condition the canonical function enforces.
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
        IF NEW.scheduled_opens_at > clock_timestamp() THEN
            RAISE EXCEPTION 'Election cannot open before the announced opening time';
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

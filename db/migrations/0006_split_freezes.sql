-- db/migrations/0006_split_freezes.sql
-- T123: split roster and ballot freezes, immutable counts/hashes, permanent
-- snapshot guards, temporary reconciliation addendum, and replacement guards.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Election columns and format constraints
--------------------------------------------------------------------------------

ALTER TABLE election ADD COLUMN IF NOT EXISTS ballot_frozen boolean NOT NULL DEFAULT false;
ALTER TABLE election ADD COLUMN IF NOT EXISTS frozen_ballot_at timestamptz NULL;
ALTER TABLE election ADD COLUMN IF NOT EXISTS roster_additions_hash text NULL;
ALTER TABLE election ADD COLUMN IF NOT EXISTS initial_voter_count integer NULL;

-- Canonical opening time is opens_at; opened_at was redundant and unused.
ALTER TABLE election DROP COLUMN IF EXISTS opened_at;

ALTER TABLE election
    ADD CONSTRAINT election_roster_hash_format
    CHECK (roster_hash IS NULL OR roster_hash ~ '^[0-9a-f]{64}$');

ALTER TABLE election
    ADD CONSTRAINT election_ballot_hash_format
    CHECK (ballot_hash IS NULL OR ballot_hash ~ '^[0-9a-f]{64}$');

ALTER TABLE election
    ADD CONSTRAINT election_roster_additions_hash_format
    CHECK (roster_additions_hash IS NULL OR roster_additions_hash ~ '^[0-9a-f]{64}$');

ALTER TABLE election
    ADD CONSTRAINT election_initial_voter_count_nonnegative
    CHECK (initial_voter_count IS NULL OR initial_voter_count >= 0);

ALTER TABLE election
    ADD CONSTRAINT election_voter_count_nonnegative
    CHECK (voter_count IS NULL OR voter_count >= 0);

--------------------------------------------------------------------------------
-- 2. Temporary identifying addendum and permanent snapshot uniqueness
--------------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS reconciliation_addendum (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    election_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload jsonb NOT NULL,
    payload_hash text NOT NULL,
    CONSTRAINT reconciliation_addendum_election_key UNIQUE (election_id),
    CONSTRAINT reconciliation_addendum_hash_format
        CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT reconciliation_addendum_election_fk
        FOREIGN KEY (election_id) REFERENCES election(id)
);

CREATE UNIQUE INDEX IF NOT EXISTS tally_snapshot_election_key
    ON tally_snapshot(election_id);

CREATE UNIQUE INDEX IF NOT EXISTS reconciliation_snapshot_election_key
    ON reconciliation_snapshot(election_id);

ALTER TABLE tally_snapshot
    ADD CONSTRAINT tally_snapshot_hash_format
    CHECK (payload_hash ~ '^[0-9a-f]{64}$');

ALTER TABLE reconciliation_snapshot
    ADD CONSTRAINT reconciliation_snapshot_hash_format
    CHECK (payload_hash ~ '^[0-9a-f]{64}$');

REVOKE ALL ON reconciliation_addendum FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE ALL ON tally_snapshot FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE ALL ON reconciliation_snapshot FROM PUBLIC, voter_app, admin_app, reporting, close_role;

--------------------------------------------------------------------------------
-- 3. Election freeze/hash/count guard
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
        v_setting_write := current_setting('voting.setting_write', true);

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

DROP TRIGGER IF EXISTS trg_election_state ON election;
CREATE TRIGGER trg_election_state
    BEFORE UPDATE ON election
    FOR EACH ROW
    EXECUTE FUNCTION trg_election_state_guard();

--------------------------------------------------------------------------------
-- 4. Position and choice guards use ballot freeze, not roster freeze
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_position_freeze_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_status text;
    v_ballot_frozen boolean;
    v_election_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_election_id := OLD.election_id;
    ELSE
        v_election_id := NEW.election_id;
    END IF;

    SELECT status, ballot_frozen INTO v_status, v_ballot_frozen
    FROM election WHERE id = v_election_id;

    IF v_status IS NULL THEN
        RAISE EXCEPTION 'Associated election not found';
    END IF;

    IF v_status <> 'draft' OR v_ballot_frozen = true THEN
        RAISE EXCEPTION 'position changes are forbidden after ballot freeze or after leaving draft';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    ELSE
        RETURN NEW;
    END IF;
END;
$$;

DROP TRIGGER IF EXISTS trg_position_freeze ON position;
CREATE TRIGGER trg_position_freeze
    BEFORE INSERT OR UPDATE OR DELETE ON position
    FOR EACH ROW
    EXECUTE FUNCTION trg_position_freeze_guard();

CREATE OR REPLACE FUNCTION trg_choice_freeze_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_status text;
    v_ballot_frozen boolean;
    v_pos_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_pos_id := OLD.position_id;
    ELSE
        v_pos_id := NEW.position_id;
    END IF;

    SELECT e.status, e.ballot_frozen INTO v_status, v_ballot_frozen
    FROM position p
    JOIN election e ON e.id = p.election_id
    WHERE p.id = v_pos_id;

    IF v_status IS NULL THEN
        RAISE EXCEPTION 'Associated position or election not found';
    END IF;

    IF v_status <> 'draft' OR v_ballot_frozen = true THEN
        RAISE EXCEPTION 'choice changes are forbidden after ballot freeze or after leaving draft';
    END IF;

    IF TG_OP = 'UPDATE' THEN
        IF OLD.is_abstain <> NEW.is_abstain THEN
            RAISE EXCEPTION 'choice.is_abstain cannot be altered once created';
        END IF;
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    ELSE
        RETURN NEW;
    END IF;
END;
$$;

DROP TRIGGER IF EXISTS trg_choice_freeze ON choice;
CREATE TRIGGER trg_choice_freeze
    BEFORE INSERT OR UPDATE OR DELETE ON choice
    FOR EACH ROW
    EXECUTE FUNCTION trg_choice_freeze_guard();

--------------------------------------------------------------------------------
-- 5. Frozen voter identity/email, additive insert and owner retention delete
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
    IF v_roster_frozen = true AND OLD.email <> NEW.email THEN
        RAISE EXCEPTION 'voter.email is immutable after roster freeze';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_voter_has_voted ON voter;
CREATE TRIGGER trg_voter_has_voted
    BEFORE INSERT OR UPDATE OR DELETE ON voter
    FOR EACH ROW
    EXECUTE FUNCTION trg_voter_has_voted_guard();

--------------------------------------------------------------------------------
-- 6. Temporary addendum append-only guard (owner retention delete only)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_reconciliation_addendum_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'reconciliation_addendum is append-only: UPDATE is forbidden';
    ELSIF TG_OP = 'DELETE' THEN
        IF current_setting('voting.purge_identifying_data', true) = 'active'
           AND session_user = 'schema_owner' THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION 'reconciliation_addendum can only be deleted by the owner retention path';
    ELSIF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'reconciliation_addendum is append-only: TRUNCATE is forbidden';
    END IF;

    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_reconciliation_addendum_no_update_delete ON reconciliation_addendum;
CREATE TRIGGER trg_reconciliation_addendum_no_update_delete
    BEFORE UPDATE OR DELETE ON reconciliation_addendum
    FOR EACH ROW
    EXECUTE FUNCTION trg_reconciliation_addendum_guard();

DROP TRIGGER IF EXISTS trg_reconciliation_addendum_no_truncate ON reconciliation_addendum;
CREATE TRIGGER trg_reconciliation_addendum_no_truncate
    BEFORE TRUNCATE ON reconciliation_addendum
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_reconciliation_addendum_guard();

--------------------------------------------------------------------------------
-- 7. Permanent snapshots: immutable even for the owner
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION trg_permanent_snapshot_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'permanent snapshots are append-only: % is forbidden for every role including owner', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_tally_snapshot_no_update_delete ON tally_snapshot;
CREATE TRIGGER trg_tally_snapshot_no_update_delete
    BEFORE UPDATE OR DELETE ON tally_snapshot
    FOR EACH ROW
    EXECUTE FUNCTION trg_permanent_snapshot_guard();

DROP TRIGGER IF EXISTS trg_tally_snapshot_no_truncate ON tally_snapshot;
CREATE TRIGGER trg_tally_snapshot_no_truncate
    BEFORE TRUNCATE ON tally_snapshot
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_permanent_snapshot_guard();

DROP TRIGGER IF EXISTS trg_reconciliation_snapshot_no_update_delete ON reconciliation_snapshot;
CREATE TRIGGER trg_reconciliation_snapshot_no_update_delete
    BEFORE UPDATE OR DELETE ON reconciliation_snapshot
    FOR EACH ROW
    EXECUTE FUNCTION trg_permanent_snapshot_guard();

DROP TRIGGER IF EXISTS trg_reconciliation_snapshot_no_truncate ON reconciliation_snapshot;
CREATE TRIGGER trg_reconciliation_snapshot_no_truncate
    BEFORE TRUNCATE ON reconciliation_snapshot
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_permanent_snapshot_guard();

--------------------------------------------------------------------------------
-- 8. Defense-in-depth EXECUTE revokes
--------------------------------------------------------------------------------

REVOKE EXECUTE ON FUNCTION trg_election_state_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_position_freeze_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_choice_freeze_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_voter_has_voted_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_reconciliation_addendum_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_permanent_snapshot_guard() FROM PUBLIC;

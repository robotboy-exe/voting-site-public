-- db/migrations/0005_triggers.sql
-- Base triggers enforcing immutability guards, one-way voter.has_voted, freeze guards, and append-only audit tables.
-- Created by schema_owner.

-- 1. One-way voter.has_voted trigger (false -> true only)
CREATE OR REPLACE FUNCTION trg_voter_has_voted_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF OLD.has_voted = true AND NEW.has_voted = false THEN
        RAISE EXCEPTION 'voter.has_voted cannot be flipped from true to false';
    END IF;
    -- Disallow altering matric_number or id
    IF OLD.matric_number <> NEW.matric_number OR OLD.id <> NEW.id THEN
        RAISE EXCEPTION 'voter identifier and matric_number are immutable';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_voter_has_voted ON voter;
CREATE TRIGGER trg_voter_has_voted
    BEFORE UPDATE ON voter
    FOR EACH ROW
    EXECUTE FUNCTION trg_voter_has_voted_guard();


-- 2. Append-only trigger for selection table
-- Reject UPDATE, DELETE, TRUNCATE for all roles.
-- Exception: owner-only purge_identifying_data via session flag 'voting.purge_identifying_data' = 'active'.
CREATE OR REPLACE FUNCTION trg_selection_append_only_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF current_setting('voting.purge_identifying_data', true) = 'active' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        ELSIF TG_OP = 'TRUNCATE' THEN
            RETURN NULL;
        END IF;
    END IF;

    RAISE EXCEPTION 'selection table is append-only: % is forbidden', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_selection_no_update_delete ON selection;
CREATE TRIGGER trg_selection_no_update_delete
    BEFORE UPDATE OR DELETE ON selection
    FOR EACH ROW
    EXECUTE FUNCTION trg_selection_append_only_guard();

DROP TRIGGER IF EXISTS trg_selection_no_truncate ON selection;
CREATE TRIGGER trg_selection_no_truncate
    BEFORE TRUNCATE ON selection
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_selection_append_only_guard();


-- 3. Append-only trigger for admin_action
CREATE OR REPLACE FUNCTION trg_admin_action_append_only_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF current_setting('voting.purge_identifying_data', true) = 'active' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        ELSIF TG_OP = 'TRUNCATE' THEN
            RETURN NULL;
        END IF;
    END IF;

    RAISE EXCEPTION 'admin_action table is append-only: % is forbidden', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_admin_action_no_update_delete ON admin_action;
CREATE TRIGGER trg_admin_action_no_update_delete
    BEFORE UPDATE OR DELETE ON admin_action
    FOR EACH ROW
    EXECUTE FUNCTION trg_admin_action_append_only_guard();

DROP TRIGGER IF EXISTS trg_admin_action_no_truncate ON admin_action;
CREATE TRIGGER trg_admin_action_no_truncate
    BEFORE TRUNCATE ON admin_action
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_admin_action_append_only_guard();


-- 4. Append-only trigger for security_event
CREATE OR REPLACE FUNCTION trg_security_event_append_only_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF current_setting('voting.purge_identifying_data', true) = 'active' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        ELSIF TG_OP = 'TRUNCATE' THEN
            RETURN NULL;
        END IF;
    END IF;

    RAISE EXCEPTION 'security_event table is append-only: % is forbidden', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_security_event_no_update_delete ON security_event;
CREATE TRIGGER trg_security_event_no_update_delete
    BEFORE UPDATE OR DELETE ON security_event
    FOR EACH ROW
    EXECUTE FUNCTION trg_security_event_append_only_guard();

DROP TRIGGER IF EXISTS trg_security_event_no_truncate ON security_event;
CREATE TRIGGER trg_security_event_no_truncate
    BEFORE TRUNCATE ON security_event
    FOR EACH STATEMENT
    EXECUTE FUNCTION trg_security_event_append_only_guard();


-- 5. Freeze guard for position table (changes allowed only in draft)
CREATE OR REPLACE FUNCTION trg_position_freeze_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_status text;
    v_frozen boolean;
    v_election_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_election_id := OLD.election_id;
    ELSE
        v_election_id := NEW.election_id;
    END IF;

    SELECT status, roster_frozen INTO v_status, v_frozen
    FROM election WHERE id = v_election_id;

    IF v_status IS NULL THEN
        RAISE EXCEPTION 'Associated election not found';
    END IF;

    IF v_status <> 'draft' OR v_frozen = true THEN
        RAISE EXCEPTION 'position changes are forbidden after election is frozen or left draft';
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


-- 6. Freeze guard for choice table (changes allowed only in draft)
CREATE OR REPLACE FUNCTION trg_choice_freeze_guard()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_status text;
    v_frozen boolean;
    v_pos_id uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_pos_id := OLD.position_id;
    ELSE
        v_pos_id := NEW.position_id;
    END IF;

    SELECT e.status, e.roster_frozen INTO v_status, v_frozen
    FROM position p
    JOIN election e ON e.id = p.election_id
    WHERE p.id = v_pos_id;

    IF v_status IS NULL THEN
        RAISE EXCEPTION 'Associated position or election not found';
    END IF;

    IF v_status <> 'draft' OR v_frozen = true THEN
        RAISE EXCEPTION 'choice changes are forbidden after election is frozen or left draft';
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


-- 7. Election state transition and settings guard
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

    -- Settings protection when not in draft
    IF OLD.status <> 'draft' THEN
        v_setting_write := current_setting('voting.setting_write', true);

        -- Check if settings were touched without authorized transaction flag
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

-- Revoke EXECUTE on trigger functions from PUBLIC explicitly as defense-in-depth
REVOKE EXECUTE ON FUNCTION trg_voter_has_voted_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_selection_append_only_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_admin_action_append_only_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_security_event_append_only_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_position_freeze_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_choice_freeze_guard() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trg_election_state_guard() FROM PUBLIC;


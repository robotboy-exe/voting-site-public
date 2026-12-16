-- db/migrations/0048_reporting_dormancy.sql
-- T218: reporting is dormant (constitution v2.0.1). Reset every application-function
-- EXECUTE grant held by voter_app, admin_app, reporting and close_role, then grant
-- only the v2.0.1 allowlists (contracts/db-functions.md "Grants summary" and
-- data-model.md function table).
--
-- Removed by the reset (none is an active function):
--   reporting:  public_election_info, reporting_turnout, reporting_results,
--               get_tally, get_reconciliation (the whole role is inert)
--   voter_app:  get_tally (voters read closed results through voter_results, T222)
--   sender, help-desk, cap-reset, voter-turnout and observer functions: already without
--   any application-role grant since 0039/0041; the reset keeps them that way and
--   a later migration cannot silently re-expose them.
--
-- This migration redefines no function and does not touch any function body.
-- Table and sequence privileges: none, as before (re-asserted). PUBLIC keeps no EXECUTE.
-- Role login attributes are not a migration concern (bootstrap, T219).
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Reset: no application-function grant for any application role, none for PUBLIC
--------------------------------------------------------------------------------

-- Application functions only: extension members (pgcrypto) keep whatever grants they have.
DO $reset$
DECLARE
    v_fn regprocedure;
BEGIN
    FOR v_fn IN
        SELECT p.oid::regprocedure
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.prokind IN ('f', 'p')
          AND p.proowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
          AND NOT EXISTS (
              SELECT 1 FROM pg_depend d
              WHERE d.objid = p.oid AND d.deptype = 'e'
          )
    LOOP
        EXECUTE format(
            'REVOKE ALL ON FUNCTION %s FROM PUBLIC, voter_app, admin_app, reporting, close_role',
            v_fn
        );
    END LOOP;
END
$reset$;

REVOKE ALL ON ALL TABLES IN SCHEMA public
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public
    FROM PUBLIC, voter_app, admin_app, reporting, close_role;

--------------------------------------------------------------------------------
-- 2. voter_app allowlist
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app;
GRANT EXECUTE ON FUNCTION voter_login(text, bytea, bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_ballot(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION cast_vote(bytea, jsonb) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_confirmation(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_logout(bytea) TO voter_app;

--------------------------------------------------------------------------------
-- 3. admin_app allowlist
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION public_election_info() TO admin_app;
GRANT EXECUTE ON FUNCTION admin_start_session(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_touch(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_step_up(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_end_session(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_import_roster(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_get_ballot(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze_roster(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze_ballot(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_set_settings(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_get_settings(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_close_election(bytea, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_status(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_turnout(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_live_tally(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_list_actions(bytea, integer) TO admin_app;
GRANT EXECUTE ON FUNCTION certify_results(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION get_tally() TO admin_app;
GRANT EXECUTE ON FUNCTION get_reconciliation() TO admin_app;
GRANT EXECUTE ON FUNCTION get_reconciliation_addendum(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 4. reporting: inert, no grant
-- 5. close_role: close_election only
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION close_election(text) TO close_role;

--------------------------------------------------------------------------------
-- 6. Default privileges: new objects stay closed to every role
--------------------------------------------------------------------------------

ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public
    REVOKE EXECUTE ON ROUTINES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public
    REVOKE ALL ON TABLES FROM PUBLIC, voter_app, admin_app, reporting, close_role;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM PUBLIC, voter_app, admin_app, reporting, close_role;

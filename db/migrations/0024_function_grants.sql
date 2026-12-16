-- db/migrations/0024_function_grants.sql
-- T129: explicit EXECUTE grants per role for every function created so far,
-- PUBLIC revoked, and zero table/sequence privileges preserved.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Revoke all execution from PUBLIC and all app roles
--------------------------------------------------------------------------------

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;
REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA public FROM PUBLIC;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, voter_app, admin_app, reporting, close_role;

REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM voter_app, admin_app, reporting, close_role;
REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA public FROM voter_app, admin_app, reporting, close_role;

--------------------------------------------------------------------------------
-- 2. Explicit grants for voter_app
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app;
GRANT EXECUTE ON FUNCTION voter_login(text, bytea, bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_ballot(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION cast_vote(bytea, jsonb) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_confirmation(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION voter_logout(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION get_turnout_for_session(bytea) TO voter_app;
GRANT EXECUTE ON FUNCTION get_tally() TO voter_app;

--------------------------------------------------------------------------------
-- 3. Explicit grants for admin_app
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION public_election_info() TO admin_app;
GRANT EXECUTE ON FUNCTION admin_start_session(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_touch(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_step_up(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_end_session(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_import_roster(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_upsert_ballot(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze_roster(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze_ballot(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_freeze(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_add_voter(bytea, text, text, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_reset_daily_cap(bytea, integer) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_set_settings(bytea, jsonb) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_set_schedule(bytea, timestamptz, integer) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_open_election(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_extend_election(bytea, timestamptz, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_close_election(bytea, text) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_status(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_turnout(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_list_actions(bytea, integer) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_request_send(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_issue_helpdesk_code(bytea, text, bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION admin_void_code(bytea, uuid, text) TO admin_app;
GRANT EXECUTE ON FUNCTION certify_results(bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION generate_voting_code() TO admin_app;
GRANT EXECUTE ON FUNCTION sender_start_batch(integer) TO admin_app;
GRANT EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) TO admin_app;
GRANT EXECUTE ON FUNCTION sender_mark_sent(uuid, uuid) TO admin_app;
GRANT EXECUTE ON FUNCTION sender_mark_failed(uuid, uuid, text) TO admin_app;
GRANT EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) TO admin_app;
GRANT EXECUTE ON FUNCTION sender_quota_status() TO admin_app;
GRANT EXECUTE ON FUNCTION get_tally() TO admin_app;
GRANT EXECUTE ON FUNCTION get_reconciliation() TO admin_app;
GRANT EXECUTE ON FUNCTION get_reconciliation_addendum(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 4. Explicit grants for reporting
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION public_election_info() TO reporting;
GRANT EXECUTE ON FUNCTION reporting_turnout() TO reporting;
GRANT EXECUTE ON FUNCTION reporting_results() TO reporting;
GRANT EXECUTE ON FUNCTION get_tally() TO reporting;
GRANT EXECUTE ON FUNCTION get_reconciliation() TO reporting;

--------------------------------------------------------------------------------
-- 5. Explicit grants for close_role
--------------------------------------------------------------------------------

GRANT EXECUTE ON FUNCTION close_election(text) TO close_role;

--------------------------------------------------------------------------------
-- 6. Schema owner default privileges
--------------------------------------------------------------------------------

ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE EXECUTE ON ROUTINES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC, voter_app, admin_app, reporting, close_role;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC, voter_app, admin_app, reporting, close_role;

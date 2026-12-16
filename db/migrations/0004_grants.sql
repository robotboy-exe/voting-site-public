-- db/migrations/0004_grants.sql
-- Role grants, privilege lockdown, and search_path pinning for Online Student Election.
-- Executed by schema_owner.

-- 1. Ensure PUBLIC cannot create anything in schema public
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO voter_app, admin_app, reporting, close_role;

-- 2. Revoke all privileges on all tables, views, sequences from PUBLIC and all app roles
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, voter_app, admin_app, reporting, close_role;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, voter_app, admin_app, reporting, close_role;

-- 3. Revoke EXECUTE on all functions/routines from PUBLIC
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;
REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA public FROM PUBLIC;

-- 4. Pin default privileges for schema_owner:
-- Never grant table/sequence access to app roles
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner REVOKE ALL ON TABLES FROM PUBLIC, voter_app, admin_app, reporting, close_role;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC, voter_app, admin_app, reporting, close_role;

ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner REVOKE ALL ON SEQUENCES FROM PUBLIC, voter_app, admin_app, reporting, close_role;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC, voter_app, admin_app, reporting, close_role;

-- Never grant EXECUTE to PUBLIC on routines/functions
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner REVOKE EXECUTE ON ROUTINES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE schema_owner IN SCHEMA public REVOKE EXECUTE ON ROUTINES FROM PUBLIC;

-- Explicitly ensure triggers cannot be bypassed by non-superusers
-- (voter_app, admin_app, reporting have NO table access anyway)

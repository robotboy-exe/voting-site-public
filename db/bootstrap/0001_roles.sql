-- db/bootstrap/0001_roles.sql
-- Run as database superuser (e.g. postgres) during initial database setup.
-- Explicit first-time role creation only. Existing cluster-wide roles, passwords,
-- and attributes are NEVER altered when rebuilding a database.

SET password_encryption = 'scram-sha-256';

-- 1. schema_owner: created only if not present
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schema_owner') AS need_schema_owner \gset
\if :need_schema_owner
\getenv schema_owner_password SCHEMA_OWNER_DB_PASSWORD
CREATE ROLE schema_owner WITH LOGIN CREATEDB NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD :'schema_owner_password';
\unset schema_owner_password
\endif

-- 2. voter_app: created only if not present
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voter_app') AS need_voter_app \gset
\if :need_voter_app
\getenv voter_app_password VOTER_APP_DB_PASSWORD
CREATE ROLE voter_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD :'voter_app_password';
\unset voter_app_password
\endif

-- 3. admin_app: created only if not present
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'admin_app') AS need_admin_app \gset
\if :need_admin_app
\getenv admin_app_password ADMIN_APP_DB_PASSWORD
CREATE ROLE admin_app WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD :'admin_app_password';
\unset admin_app_password
\endif

-- 4. reporting: dormant since constitution v2.0.1. Retained only as a passwordless NOLOGIN
--    role that owns nothing and holds no application grant (migration 0048). No reporting
--    password or connection is ever required or created.
--    First-time creation is NOLOGIN. An EXISTING reporting role is never altered by default
--    (production-safe): if it can still log in or holds a password, this script prints a
--    warning and changes nothing. A test cluster is transitioned only by an explicit opt-in:
--      RETIRE_REPORTING_LOGIN=yes ./scripts/bootstrap_db.sh ...
--    which runs exactly ALTER ROLE reporting NOLOGIN PASSWORD NULL and nothing else.
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reporting') AS need_reporting \gset
\if :need_reporting
CREATE ROLE reporting WITH NOLOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION;
\else
SELECT (r.rolcanlogin OR a.rolpassword IS NOT NULL) AS reporting_still_active
FROM pg_roles r JOIN pg_authid a ON a.oid = r.oid
WHERE r.rolname = 'reporting' \gset
\if :reporting_still_active
\set retire_reporting_login no
\getenv retire_reporting_login RETIRE_REPORTING_LOGIN
SELECT (:'retire_reporting_login' = 'yes') AS do_retire_reporting \gset
\if :do_retire_reporting
ALTER ROLE reporting WITH NOLOGIN PASSWORD NULL;
\echo 'NOTICE: existing role reporting transitioned to NOLOGIN with no password (RETIRE_REPORTING_LOGIN=yes).'
\else
\echo 'WARNING: existing role reporting still has LOGIN or a password. It is dormant (v2.0.1) and must not log in.'
\echo 'WARNING: bootstrap does not alter existing roles. To retire it, rerun with RETIRE_REPORTING_LOGIN=yes'
\echo 'WARNING: or run: ALTER ROLE reporting WITH NOLOGIN PASSWORD NULL;'
\endif
\endif
\endif

-- 5. close_role: created only if not present
SELECT NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'close_role') AS need_close_role \gset
\if :need_close_role
\getenv close_role_password CLOSE_ROLE_DB_PASSWORD
CREATE ROLE close_role WITH LOGIN NOSUPERUSER NOBYPASSRLS NOREPLICATION PASSWORD :'close_role_password';
\unset close_role_password
\endif

-- 2. Revoke default privileges from PUBLIC on functions and schema
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC;

-- 3. Install pgcrypto extension (for gen_random_bytes in voting code generation)
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;

-- 4. Set schema ownership to schema_owner
ALTER SCHEMA public OWNER TO schema_owner;
GRANT USAGE ON SCHEMA public TO voter_app, admin_app, reporting, close_role;

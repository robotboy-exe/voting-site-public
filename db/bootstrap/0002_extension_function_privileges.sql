-- db/bootstrap/0002_extension_function_privileges.sql  (T272)
-- Run as the database superuser (e.g. postgres), after 0001_roles.sql, in the target database.
-- Also run by scripts/fix_extension_function_privileges.sh to repair an already-built database.
-- Idempotent: running it twice changes nothing the second time and prints no WARNING.
--
-- Why this exists: pgcrypto is created by the superuser, so its functions are owned by the superuser and
-- carry the default "PUBLIC may EXECUTE". Migrations run as schema_owner, which does not own them, so their
-- `REVOKE EXECUTE ... FROM PUBLIC` could not touch them (PostgreSQL printed "no privileges could be
-- revoked"). Rule (AGENTS.md hard rule 1): the app roles execute named application functions only and
-- PUBLIC executes no function. Built-ins in pg_catalog and information_schema are out of scope.
--
-- Result for every extension-member function outside pg_catalog and information_schema:
--   * PUBLIC: no EXECUTE
--   * voter_app, admin_app, close_role, reporting: no explicit EXECUTE
--   * schema_owner: EXECUTE (the SECURITY DEFINER functions it owns, such as generate_voting_code(), call
--     gen_random_bytes() as schema_owner)
-- and default privileges so a future function created by the same superuser (a later extension, or a
-- pgcrypto upgrade) is born without PUBLIC EXECUTE and with EXECUTE for schema_owner.

\set ON_ERROR_STOP on

SELECT current_user AS fix_super \gset

-- 1. Default privileges for FUTURE functions created by this superuser in this database.
ALTER DEFAULT PRIVILEGES FOR ROLE :"fix_super" REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE :"fix_super" GRANT EXECUTE ON FUNCTIONS TO schema_owner;

-- 2. Existing extension functions.
DO $fix$
DECLARE
    f record;
    o record;
    app_roles text;
    n_public integer := 0;
    n_app integer := 0;
    n_grant integer := 0;
    bad text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schema_owner') THEN
        RAISE EXCEPTION 'role schema_owner does not exist; run db/bootstrap/0001_roles.sql first';
    END IF;

    -- Default privileges for any other role that owns extension functions here.
    FOR o IN
        SELECT DISTINCT pg_get_userbyid(p.proowner) AS owner_name
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
    LOOP
        IF o.owner_name <> current_user THEN
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC', o.owner_name);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I GRANT EXECUTE ON FUNCTIONS TO schema_owner', o.owner_name);
        END IF;
    END LOOP;

    SELECT string_agg(quote_ident(rolname), ', ' ORDER BY rolname) INTO app_roles
    FROM pg_roles WHERE rolname IN ('voter_app', 'admin_app', 'close_role', 'reporting');

    FOR f IN
        SELECT p.oid, p.oid::regprocedure::text AS sig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
        ORDER BY 2
    LOOP
        -- Only revoke what is really there, so a second run prints nothing.
        IF has_function_privilege('public', f.oid, 'EXECUTE') THEN
            EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f.sig);
            n_public := n_public + 1;
        END IF;
        IF app_roles IS NOT NULL AND EXISTS (
            SELECT 1
            FROM pg_proc p2, LATERAL aclexplode(p2.proacl) a
            JOIN pg_roles r ON r.oid = a.grantee
            WHERE p2.oid = f.oid AND r.rolname IN ('voter_app', 'admin_app', 'close_role', 'reporting')
        ) THEN
            EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM %s', f.sig, app_roles);
            n_app := n_app + 1;
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM pg_proc p2, LATERAL aclexplode(p2.proacl) a
            WHERE p2.oid = f.oid AND a.grantee = 'schema_owner'::regrole AND a.privilege_type = 'EXECUTE'
        ) THEN
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO schema_owner', f.sig);
            n_grant := n_grant + 1;
        END IF;
    END LOOP;

    -- Self-check: fail the whole transaction rather than report success with a leak left behind.
    SELECT string_agg(x.sig, ', ' ORDER BY x.sig) INTO bad
    FROM (
        SELECT p.oid::regprocedure::text AS sig
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_depend d ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'e'
        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND (has_function_privilege('public', p.oid, 'EXECUTE')
               OR EXISTS (SELECT 1 FROM pg_roles r
                          WHERE r.rolname IN ('voter_app', 'admin_app', 'close_role', 'reporting')
                            AND has_function_privilege(r.oid, p.oid, 'EXECUTE')))
    ) x;
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'extension functions still executable by PUBLIC or an app role: %', bad;
    END IF;

    RAISE NOTICE 'T272: extension functions revoked from PUBLIC: %, revoked from app roles: %, granted to schema_owner: %',
        n_public, n_app, n_grant;
END
$fix$;

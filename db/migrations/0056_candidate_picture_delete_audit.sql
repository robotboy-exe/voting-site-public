-- db/migrations/0056_candidate_picture_delete_audit.sql
-- T288: audit entry for deleting an unused candidate picture file from the admin console.
--
-- Additive only: one new function, following the 0055 pattern. No table, column, constraint,
-- existing function or grant changes, and nothing the ballot fingerprint covers. The file itself
-- is removed by the app after this function accepts; the app has no table access, so the audit
-- row has to be written here. The details hold the digest only: no filename, no ballot contents,
-- no voter data.
--
-- Rules enforced here, not only in the app: a valid admin session with a fresh authenticator
-- code, a draft election with an unfrozen ballot, a well-formed digest, and no choice of the saved
-- ballot referencing the picture.

CREATE OR REPLACE FUNCTION admin_record_picture_delete(
    p_admin_session_hash bytea,
    p_image_sha256 text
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
BEGIN
    SELECT * INTO v_election FROM election LIMIT 1 FOR UPDATE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_check := internal_admin_check(p_admin_session_hash, true);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    IF v_election.status <> 'draft' OR v_election.ballot_frozen = true THEN
        RETURN jsonb_build_object('status', 'ballot_frozen');
    END IF;

    IF p_image_sha256 IS NULL OR p_image_sha256 !~ '^[0-9a-f]{64}$' THEN
        RETURN jsonb_build_object('status', 'invalid_image');
    END IF;

    IF EXISTS (SELECT 1 FROM choice WHERE image_sha256 = p_image_sha256) THEN
        RETURN jsonb_build_object('status', 'picture_in_use');
    END IF;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'delete_candidate_picture',
        jsonb_build_object('image_sha256', p_image_sha256)
    );

    RETURN jsonb_build_object('status', 'ok');
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_record_picture_delete(bytea, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_record_picture_delete(bytea, text) TO admin_app;

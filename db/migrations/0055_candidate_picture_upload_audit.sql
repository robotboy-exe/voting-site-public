-- db/migrations/0055_candidate_picture_upload_audit.sql
-- T276: audit entry for a candidate picture uploaded from the admin console.
--
-- Additive only: one new function. No table, column, constraint, existing function or grant changes,
-- and nothing the ballot fingerprint covers. The picture file itself is stored by the app under
-- app/static/candidates/<sha256>.webp (the same place and naming as before); this function records
-- that an upload happened. The details hold the digest and byte size only: no filename from the
-- uploader, no ballot contents, no voter data.
--
-- Like admin_upsert_ballot it needs a valid admin session with a fresh step-up code and refuses
-- once the ballot is frozen or the election has left draft.

CREATE OR REPLACE FUNCTION admin_record_picture_upload(
    p_admin_session_hash bytea,
    p_image_sha256 text,
    p_size_bytes integer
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

    IF p_image_sha256 IS NULL OR p_image_sha256 !~ '^[0-9a-f]{64}$'
       OR p_size_bytes IS NULL OR p_size_bytes < 1 OR p_size_bytes > 102400 THEN
        RETURN jsonb_build_object('status', 'invalid_image');
    END IF;

    INSERT INTO admin_action (actor, action, details)
    VALUES (
        'chairman',
        'upload_candidate_picture',
        jsonb_build_object('image_sha256', p_image_sha256, 'size_bytes', p_size_bytes)
    );

    RETURN jsonb_build_object('status', 'ok');
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_record_picture_upload(bytea, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_record_picture_upload(bytea, text, integer) TO admin_app;

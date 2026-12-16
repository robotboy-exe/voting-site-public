-- db/migrations/0003_functions.sql
-- Function definitions for Online Student Election.
-- All functions are SECURITY DEFINER with search_path pinned to pg_catalog, public, pg_temp.
-- EXECUTE is revoked from PUBLIC on every function.

--------------------------------------------------------------------------------
-- Public / Shared Functions
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION public_election_info()
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT jsonb_build_object(
        'status', e.status,
        'scheduled_opens_at', e.scheduled_opens_at,
        'opens_at', e.opens_at,
        'closes_at', e.closes_at,
        'published_closes_at', e.published_closes_at,
        'window_minutes', e.window_minutes,
        'grace_minutes', e.grace_minutes,
        'roster_frozen', e.roster_frozen,
        'roster_hash', e.roster_hash,
        'ballot_hash', e.ballot_hash,
        'voter_count', e.voter_count,
        'server_time', clock_timestamp()
    )
    FROM election e
    LIMIT 1;
$$;

REVOKE EXECUTE ON FUNCTION public_election_info() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public_election_info() TO voter_app, admin_app, reporting;


-- Internal helper for turnout (used by get_turnout_for_session and voter confirmation)
CREATE OR REPLACE FUNCTION internal_turnout()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_registered integer;
    v_voted integer;
    v_pct numeric;
BEGIN
    SELECT count(*)::integer INTO v_registered FROM voter;
    SELECT count(*)::integer INTO v_voted FROM voter WHERE has_voted = true;

    IF v_registered > 0 THEN
        v_pct := round((v_voted::numeric / v_registered::numeric) * 100.0, 1);
    ELSE
        v_pct := 0.0;
    END IF;

    RETURN jsonb_build_object(
        'registered', v_registered,
        'voted', v_voted,
        'turnout_percent', v_pct
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION internal_turnout() FROM PUBLIC;


CREATE OR REPLACE FUNCTION get_turnout_for_session(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_voter_id uuid;
    v_state text;
    v_has_voted boolean;
    v_turnout jsonb;
BEGIN
    SELECT s.voter_id, s.state, v.has_voted
    INTO v_voter_id, v_state, v_has_voted
    FROM voter_session s
    JOIN voter v ON v.id = s.voter_id
    WHERE s.token_hash = p_session_hash;

    IF v_voter_id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    IF v_state <> 'complete' AND v_has_voted IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'not_voted');
    END IF;

    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_turnout->'registered',
        'voted', v_turnout->'voted',
        'turnout_percent', v_turnout->'turnout_percent'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION get_turnout_for_session(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION get_turnout_for_session(bytea) TO voter_app;


--------------------------------------------------------------------------------
-- Code Issuance and Sender Functions (T075)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION generate_voting_code()
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_alphabet text := 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
    v_len integer := 32;
    v_bytes bytea;
    v_code text := '';
    i integer;
    b integer;
BEGIN
    v_bytes := gen_random_bytes(12);
    FOR i IN 0..11 LOOP
        b := get_byte(v_bytes, i);
        v_code := v_code || substr(v_alphabet, (b % v_len) + 1, 1);
    END LOOP;
    RETURN v_code;
END;
$$;

REVOKE EXECUTE ON FUNCTION generate_voting_code() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION generate_voting_code() TO admin_app;


CREATE OR REPLACE FUNCTION sender_quota_status()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_cap integer;
    v_sent_last_24h integer;
    v_remaining integer;
    v_oldest_sent timestamptz;
    v_resets_at timestamptz;
BEGIN
    SELECT daily_send_cap INTO v_cap FROM election LIMIT 1;
    IF v_cap IS NULL THEN
        v_cap := 300;
    END IF;

    SELECT count(*)::integer, min(sent_at)
    INTO v_sent_last_24h, v_oldest_sent
    FROM send_record
    WHERE status = 'sent'
      AND sent_at >= clock_timestamp() - interval '24 hours';

    v_remaining := v_cap - v_sent_last_24h;
    IF v_remaining < 0 THEN
        v_remaining := 0;
    END IF;

    IF v_sent_last_24h > 0 AND v_oldest_sent IS NOT NULL THEN
        v_resets_at := v_oldest_sent + interval '24 hours';
    ELSE
        v_resets_at := clock_timestamp();
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'sent_last_24h', v_sent_last_24h,
        'cap', v_cap,
        'remaining', v_remaining,
        'window_resets_at', v_resets_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_quota_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_quota_status() TO admin_app;


CREATE OR REPLACE FUNCTION sender_start_batch(p_limit integer)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_batch_id uuid;
    v_sent_last_24h integer;
    v_remaining integer;
    v_fetch_limit integer;
    v_voters jsonb;
    rec record;
BEGIN
    -- Acquire transaction advisory lock to serialize batch start and reservation
    PERFORM pg_advisory_xact_lock(hashtext('sender_batch_reservation_lock'));

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.roster_frozen IS NOT TRUE THEN
        RETURN jsonb_build_object('status', 'roster_not_frozen');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'election_closed');
    END IF;

    -- Cleanup stale running batches older than 2 hours
    UPDATE send_batch
    SET status = 'failed',
        note = 'stale_batch',
        finished_at = clock_timestamp()
    WHERE status = 'running'
      AND started_at < clock_timestamp() - interval '2 hours';

    -- Refuse starting a new batch if an active batch is currently running
    IF EXISTS (
        SELECT 1 FROM send_batch
        WHERE status = 'running'
    ) THEN
        RETURN jsonb_build_object('status', 'batch_already_running');
    END IF;

    -- 1. Void any codes whose send_record has been pending for >= 2 hours and mark failed.
    -- Lock send_record and voting_code rows FOR UPDATE to serialize with concurrent send / issue.
    FOR rec IN
        SELECT sr.id AS send_record_id, sr.code_id
        FROM send_record sr
        JOIN send_batch sb ON sb.id = sr.batch_id
        LEFT JOIN voting_code vc ON vc.id = sr.code_id
        WHERE sr.status = 'pending'
          AND sr.sent_at IS NULL
          AND (
              (vc.issued_at IS NOT NULL AND vc.issued_at <= clock_timestamp() - interval '2 hours')
              OR
              (sb.started_at <= clock_timestamp() - interval '2 hours')
          )
        FOR UPDATE OF sr
    LOOP
        -- Only void and fail if still pending
        UPDATE voting_code
        SET state = 'void'
        WHERE id = rec.code_id AND state = 'active';

        UPDATE send_record
        SET status = 'failed', failure_note = 'stale_pending'
        WHERE id = rec.send_record_id AND status = 'pending';
    END LOOP;

    -- 2. Quota check: sent in last 24h + pending not stale (< 2h old)
    SELECT count(*)::integer INTO v_sent_last_24h
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
       OR (
           sr.status = 'pending'
           AND (
               (vc.issued_at IS NOT NULL AND vc.issued_at > clock_timestamp() - interval '2 hours')
               OR
               (vc.issued_at IS NULL AND sb.started_at > clock_timestamp() - interval '2 hours')
           )
       );

    v_remaining := v_election.daily_send_cap - v_sent_last_24h;
    IF v_remaining <= 0 THEN
        RETURN jsonb_build_object(
            'status', 'quota_exceeded',
            'sent_last_24h', v_sent_last_24h,
            'cap', v_election.daily_send_cap,
            'remaining', 0
        );
    END IF;

    v_fetch_limit := LEAST(COALESCE(p_limit, v_remaining), v_remaining);

    -- 3. Create send_batch
    INSERT INTO send_batch (status, recipient_count)
    VALUES ('running', 0)
    RETURNING id INTO v_batch_id;

    -- 4. Select eligible voters:
    -- no active code, has not voted, and no email code sent in current rolling 24h window

    SELECT coalesce(jsonb_agg(jsonb_build_object('voter_id', v.id, 'email', v.email)), '[]'::jsonb)
    INTO v_voters
    FROM (
        SELECT v.id, v.email
        FROM voter v
        WHERE v.has_voted = false
          AND NOT EXISTS (
              SELECT 1 FROM voting_code vc
              WHERE vc.voter_id = v.id AND vc.state = 'active'
          )
          AND NOT EXISTS (
              SELECT 1 FROM send_record sr
              WHERE sr.voter_id = v.id
                AND sr.status IN ('pending', 'sent')
                AND (sr.sent_at IS NULL OR sr.sent_at >= clock_timestamp() - interval '24 hours')
          )
        ORDER BY v.matric_number
        LIMIT v_fetch_limit
    ) v;

    RETURN jsonb_build_object(
        'status', 'ok',
        'batch_id', v_batch_id,
        'voters', v_voters,
        'cap', v_election.daily_send_cap,
        'sent_last_24h', v_sent_last_24h,
        'remaining', v_remaining
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_start_batch(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_start_batch(integer) TO admin_app;


CREATE OR REPLACE FUNCTION sender_issue_code(p_batch_id uuid, p_voter_id uuid, p_code_hmac bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_email text;
    v_has_voted boolean;
    v_code_id uuid;
    v_record_id uuid;
    v_daily_cap integer;
    v_used_count integer;
BEGIN
    -- Sender-specific transaction serialization: use pg_advisory_xact_lock to serialize concurrent code issuance
    -- and enforce daily_send_cap without taking FOR UPDATE on the election row (which would block cast_vote FOR SHARE).
    PERFORM pg_advisory_xact_lock(hashtext('sender_issuance_quota_lock'));

    SELECT daily_send_cap INTO v_daily_cap
    FROM election
    LIMIT 1;

    IF v_daily_cap IS NULL THEN
        v_daily_cap := 300;
    END IF;

    -- Count sent in rolling 24h + pending not stale (< 2 hours old)
    SELECT count(*)::integer INTO v_used_count
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
       OR (
           sr.status = 'pending'
           AND (
               (vc.issued_at IS NOT NULL AND vc.issued_at > clock_timestamp() - interval '2 hours')
               OR
               (vc.issued_at IS NULL AND sb.started_at > clock_timestamp() - interval '2 hours')
           )
       );

    IF v_used_count >= v_daily_cap THEN
        RETURN jsonb_build_object('status', 'quota_exceeded');
    END IF;

    SELECT email, has_voted INTO v_email, v_has_voted
    FROM voter WHERE id = p_voter_id;

    IF v_email IS NULL THEN
        RETURN jsonb_build_object('status', 'voter_not_found');
    END IF;

    IF v_has_voted = true THEN
        RETURN jsonb_build_object('status', 'already_voted');
    END IF;

    -- Void any existing active codes for the voter
    UPDATE voting_code
    SET state = 'void'
    WHERE voter_id = p_voter_id AND state = 'active';

    -- Insert new email code
    INSERT INTO voting_code (
        voter_id,
        code_hmac,
        kind,
        state,
        issued_by
    ) VALUES (
        p_voter_id,
        p_code_hmac,
        'email',
        'active',
        'sender'
    ) RETURNING id INTO v_code_id;

    -- Insert pending send_record
    INSERT INTO send_record (
        batch_id,
        voter_id,
        code_id,
        email,
        status
    ) VALUES (
        p_batch_id,
        p_voter_id,
        v_code_id,
        v_email,
        'pending'
    ) RETURNING id INTO v_record_id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'code_id', v_code_id,
        'send_record_id', v_record_id
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) TO admin_app;


CREATE OR REPLACE FUNCTION sender_mark_sent(p_batch_id uuid, p_code_id uuid)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_rows_updated integer;
BEGIN
    UPDATE send_record
    SET status = 'sent', sent_at = clock_timestamp()
    WHERE batch_id = p_batch_id AND code_id = p_code_id AND status = 'pending';

    GET DIAGNOSTICS v_rows_updated = ROW_COUNT;

    IF v_rows_updated > 0 THEN
        UPDATE send_batch
        SET recipient_count = recipient_count + v_rows_updated
        WHERE id = p_batch_id;
    END IF;
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_mark_sent(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_mark_sent(uuid, uuid) TO admin_app;


CREATE OR REPLACE FUNCTION sender_mark_failed(p_batch_id uuid, p_code_id uuid, p_note text)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_rows_updated integer;
BEGIN
    UPDATE send_record
    SET status = 'failed', failure_note = p_note
    WHERE batch_id = p_batch_id AND code_id = p_code_id AND status = 'pending';

    GET DIAGNOSTICS v_rows_updated = ROW_COUNT;

    IF v_rows_updated > 0 THEN
        UPDATE voting_code
        SET state = 'void'
        WHERE id = p_code_id AND state = 'active';
    END IF;
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_mark_failed(uuid, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_mark_failed(uuid, uuid, text) TO admin_app;


CREATE OR REPLACE FUNCTION sender_finish_batch(p_batch_id uuid, p_status text, p_note text)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_actual_sent integer;
    v_rows_updated integer;
BEGIN
    IF p_status NOT IN ('completed', 'stopped_quota', 'failed') THEN
        RETURN 'invalid_status';
    END IF;

    SELECT count(*)::integer INTO v_actual_sent
    FROM send_record
    WHERE batch_id = p_batch_id AND status = 'sent';

    UPDATE send_batch
    SET status = p_status,
        recipient_count = v_actual_sent,
        note = p_note,
        finished_at = clock_timestamp()
    WHERE id = p_batch_id AND status = 'running';

    GET DIAGNOSTICS v_rows_updated = ROW_COUNT;

    IF v_rows_updated = 0 THEN
        RETURN 'batch_not_running';
    END IF;

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) TO admin_app;


--------------------------------------------------------------------------------
-- Voter Authentication & Session Functions (T025)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_login(p_matric text, p_code_hmac bytea, p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_norm_matric text;
    v_voter voter%ROWTYPE;
    v_code voting_code%ROWTYPE;
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_session_expires_at timestamptz;
    v_turnout jsonb;
    v_retry_after integer;
BEGIN
    -- 1. Normalize matric number (trim, uppercase)
    v_norm_matric := upper(trim(COALESCE(p_matric, '')));
    IF v_norm_matric = '' OR p_code_hmac IS NULL OR p_session_hash IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    SELECT * INTO v_voter FROM voter WHERE matric_number = v_norm_matric;
    IF v_voter.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    -- 2. Find active or used code row with row-level lock (FOR UPDATE)
    -- Locking the code row serializes all state changes per voter/code, so concurrent failed logins
    -- cannot lose attempt increments, and concurrent successful logins rotate sessions safely.
    SELECT * INTO v_code
    FROM voting_code
    WHERE voter_id = v_voter.id AND state IN ('active', 'used')
    ORDER BY issued_at DESC
    LIMIT 1
    FOR UPDATE;

    IF v_code.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    -- Re-read the voted flag after waiting for the code row. cast_vote flips the
    -- flag while holding the code row, so this avoids returning ok with a stale
    -- pre-lock false value after a concurrent vote commits.
    SELECT has_voted INTO v_voter.has_voted
    FROM voter
    WHERE id = v_voter.id;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    -- 3. Check cooldown
    IF v_code.cooldown_until IS NOT NULL AND v_code.cooldown_until > v_now THEN
        INSERT INTO security_event (event_type, voter_id, code_id, details)
        VALUES ('cooldown', v_voter.id, v_code.id, jsonb_build_object('attempts', v_code.failed_attempts));
        RETURN jsonb_build_object('status', 'invalid_credentials');
    ELSIF v_code.cooldown_until IS NOT NULL AND v_code.cooldown_until <= v_now THEN
        UPDATE voting_code
        SET failed_attempts = 0, cooldown_until = NULL
        WHERE id = v_code.id;
        v_code.failed_attempts := 0;
        v_code.cooldown_until := NULL;
    END IF;

    -- 4. Check expiration
    IF v_code.expires_at IS NOT NULL AND v_code.expires_at < v_now THEN
        RETURN jsonb_build_object('status', 'invalid_credentials');
    END IF;

    -- 5. Compare HMAC
    IF v_code.code_hmac <> p_code_hmac THEN
        v_code.failed_attempts := v_code.failed_attempts + 1;
        IF v_code.failed_attempts >= v_election.max_wrong_attempts THEN
            v_code.cooldown_until := v_now + (v_election.cooldown_minutes || ' minutes')::interval;
            UPDATE voting_code
            SET failed_attempts = v_code.failed_attempts,
                cooldown_until = v_code.cooldown_until
            WHERE id = v_code.id;

            -- Security audit event (ids only, no matric or code plaintext)
            INSERT INTO security_event (event_type, voter_id, code_id, details)
            VALUES ('cooldown', v_voter.id, v_code.id, jsonb_build_object('attempts', v_code.failed_attempts));

            RETURN jsonb_build_object('status', 'invalid_credentials');
        ELSE
            UPDATE voting_code
            SET failed_attempts = v_code.failed_attempts
            WHERE id = v_code.id;

            INSERT INTO security_event (event_type, voter_id, code_id, details)
            VALUES ('login_failed', v_voter.id, v_code.id, jsonb_build_object('attempts', v_code.failed_attempts));

            RETURN jsonb_build_object('status', 'invalid_credentials');
        END IF;
    END IF;

    -- 6. If code is used and voter has_voted is true -> already_voted
    IF v_code.state = 'used' AND v_voter.has_voted = true THEN
        v_turnout := internal_turnout();
        RETURN jsonb_build_object(
            'status', 'already_voted',
            'registered', v_turnout->'registered',
            'voted', v_turnout->'voted',
            'turnout_percent', v_turnout->'turnout_percent'
        );
    END IF;

    -- 7. Check election status
    IF v_election.status = 'draft' THEN
        RETURN jsonb_build_object('status', 'polls_not_open');
    ELSIF v_election.status = 'closed' OR (v_election.closes_at IS NOT NULL AND v_now >= v_election.closes_at) THEN
        RETURN jsonb_build_object('status', 'polls_closed');
    END IF;

    -- 8. Void existing active sessions for this voter
    UPDATE voter_session
    SET state = 'void'
    WHERE voter_id = v_voter.id AND state = 'active';

    -- 9. Insert new session
    v_session_expires_at := v_now + (v_election.session_minutes || ' minutes')::interval;
    INSERT INTO voter_session (
        voter_id,
        token_hash,
        state,
        issued_at,
        expires_at
    ) VALUES (
        v_voter.id,
        p_session_hash,
        'active',
        v_now,
        v_session_expires_at
    );

    -- 10. Reset failed attempts & cooldown on success
    UPDATE voting_code
    SET failed_attempts = 0, cooldown_until = NULL
    WHERE id = v_code.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'session_expires_at', v_session_expires_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_login(text, bytea, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_login(text, bytea, bytea) TO voter_app;


CREATE OR REPLACE FUNCTION voter_logout(p_session_hash bytea)
RETURNS void
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    UPDATE voter_session
    SET state = 'void'
    WHERE token_hash = p_session_hash AND state = 'active';
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_logout(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_logout(bytea) TO voter_app;


CREATE OR REPLACE FUNCTION voter_confirmation(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_state text;
    v_turnout jsonb;
BEGIN
    SELECT state INTO v_state
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_state IS NULL OR v_state <> 'complete' THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    v_turnout := internal_turnout();
    RETURN jsonb_build_object(
        'status', 'ok',
        'registered', v_turnout->'registered',
        'voted', v_turnout->'voted',
        'turnout_percent', v_turnout->'turnout_percent'
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_confirmation(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_confirmation(bytea) TO voter_app;


--------------------------------------------------------------------------------
-- Voter Ballot Presentation (T017)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION voter_ballot(p_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session voter_session%ROWTYPE;
    v_election election%ROWTYPE;
    v_now timestamptz := clock_timestamp();
    v_positions jsonb;
BEGIN
    -- 1. Validate session is active and not expired
    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR v_session.state <> 'active' OR v_session.expires_at <= v_now THEN
        RETURN jsonb_build_object('status', 'invalid_session');
    END IF;

    -- 2. Validate election state & timing
    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL OR v_election.status = 'draft' THEN
        RETURN jsonb_build_object('status', 'polls_not_open');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'polls_closed');
    END IF;

    -- Check close time and grace window
    IF v_now >= v_election.closes_at THEN
        IF v_now > v_election.closes_at + (v_election.grace_minutes || ' minutes')::interval THEN
            RETURN jsonb_build_object('status', 'polls_closed');
        END IF;
        -- Grace window: session must have been issued before closes_at
        IF v_session.issued_at >= v_election.closes_at THEN
            RETURN jsonb_build_object('status', 'polls_closed');
        END IF;
    END IF;

    -- 3. Return election title and positions with choices ordered by display_order
    SELECT jsonb_agg(
        jsonb_build_object(
            'id', p.id,
            'title', p.title,
            'display_order', p.display_order,
            'choices', (
                SELECT jsonb_agg(
                    jsonb_build_object(
                        'id', c.id,
                        'label', c.label,
                        'is_abstain', c.is_abstain,
                        'display_order', c.display_order
                    )
                    ORDER BY c.display_order
                )
                FROM choice c
                WHERE c.position_id = p.id
            )
        )
        ORDER BY p.display_order
    )
    INTO v_positions
    FROM position p
    WHERE p.election_id = v_election.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_title', v_election.name,
        'positions', COALESCE(v_positions, '[]'::jsonb)
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION voter_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION voter_ballot(bytea) TO voter_app;


--------------------------------------------------------------------------------
-- Ballot Submission: cast_vote (T018)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION cast_vote(p_session_hash bytea, p_ballot jsonb)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_session voter_session%ROWTYPE;
    v_locked_session voter_session%ROWTYPE;
    v_election election%ROWTYPE;
    v_voter voter%ROWTYPE;
    v_code voting_code%ROWTYPE;
    v_now timestamptz;
    v_voter_id uuid;
    v_ballot_len integer;
    v_pos_count integer;
    v_item jsonb;
    v_pos_id_text text;
    v_choice_id_text text;
    v_pos_id uuid;
    v_choice_id uuid;
    v_valid_choice boolean;
    v_rows_flipped integer;
    uuid_regex text := '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$';
    seen_positions uuid[] := ARRAY[]::uuid[];
BEGIN
    -- 1. Lock the election row first (fixed lock order: election, voter, voting code, session)
    SELECT * INTO v_election
    FROM election
    LIMIT 1
    FOR SHARE;

    v_now := clock_timestamp();

    IF v_election.id IS NULL OR v_election.status <> 'open' THEN
        RETURN 'polls_closed';
    END IF;

    IF v_now >= v_election.closes_at AND
       v_now > v_election.closes_at + (v_election.grace_minutes || ' minutes')::interval THEN
        RETURN 'polls_closed';
    END IF;

    -- 2. Prelookup the session to identify the voter. It is revalidated under lock after
    -- the election lock, so a concurrent login voiding it cannot be accepted.
    SELECT * INTO v_session
    FROM voter_session
    WHERE token_hash = p_session_hash;

    IF v_session.id IS NULL OR
       v_session.state NOT IN ('active', 'complete') OR
       (v_session.state = 'active' AND v_session.expires_at <= clock_timestamp()) THEN
        RETURN 'invalid_session';
    END IF;

    v_voter_id := v_session.voter_id;

    -- 3. Whole-ballot validation before writing anything
    IF p_ballot IS NULL OR jsonb_typeof(p_ballot) <> 'array' THEN
        RETURN 'invalid_ballot';
    END IF;

    v_ballot_len := jsonb_array_length(p_ballot);
    SELECT count(*)::integer INTO v_pos_count
    FROM position
    WHERE election_id = v_election.id;

    IF v_ballot_len <> v_pos_count OR v_pos_count = 0 THEN
        RETURN 'invalid_ballot';
    END IF;

    FOR v_item IN SELECT * FROM jsonb_array_elements(p_ballot)
    LOOP
        v_pos_id_text := v_item->>'position_id';
        v_choice_id_text := v_item->>'choice_id';

        IF v_pos_id_text IS NULL OR v_choice_id_text IS NULL THEN
            RETURN 'invalid_ballot';
        END IF;

        IF lower(v_pos_id_text) !~ uuid_regex OR lower(v_choice_id_text) !~ uuid_regex THEN
            RETURN 'invalid_ballot';
        END IF;

        BEGIN
            v_pos_id := v_pos_id_text::uuid;
            v_choice_id := v_choice_id_text::uuid;
        EXCEPTION WHEN others THEN
            RETURN 'invalid_ballot';
        END;

        -- Check duplicate position entry in ballot
        IF v_pos_id = ANY(seen_positions) THEN
            RETURN 'invalid_ballot';
        END IF;
        seen_positions := array_append(seen_positions, v_pos_id);

        -- Check choice belongs to position and position belongs to this election
        SELECT EXISTS (
            SELECT 1
            FROM choice c
            JOIN position p ON p.id = c.position_id
            WHERE c.id = v_choice_id
              AND p.id = v_pos_id
              AND p.election_id = v_election.id
        ) INTO v_valid_choice;

        IF NOT v_valid_choice THEN
            RETURN 'invalid_ballot';
        END IF;
    END LOOP;

    -- 4. Lock the voter next, then the voting code, then the session.
    SELECT * INTO v_voter
    FROM voter
    WHERE id = v_voter_id
    FOR NO KEY UPDATE;

    IF v_voter.id IS NULL THEN
        RETURN 'invalid_session';
    END IF;

    SELECT * INTO v_code
    FROM voting_code
    WHERE voter_id = v_voter_id AND state IN ('active', 'used')
    ORDER BY issued_at DESC
    LIMIT 1
    FOR UPDATE;

    SELECT * INTO v_locked_session
    FROM voter_session
    WHERE id = v_session.id
    FOR UPDATE;

    -- 5. Revalidate the session after the election lock and under its row lock.
    IF v_locked_session.id IS NULL OR
       v_locked_session.state NOT IN ('active', 'complete') OR
       (v_locked_session.state = 'active' AND v_locked_session.expires_at <= clock_timestamp()) THEN
        RETURN 'invalid_session';
    END IF;

    IF v_locked_session.state = 'complete' THEN
        IF v_voter.has_voted = true THEN
            RETURN 'already_voted';
        END IF;
        RETURN 'invalid_session';
    END IF;

    IF v_now >= v_election.closes_at AND v_locked_session.issued_at >= v_election.closes_at THEN
        RETURN 'polls_closed';
    END IF;

    -- 6. Flip voter.has_voted false to true only after every validation and lock.
    IF v_voter.has_voted = true THEN
        INSERT INTO security_event (event_type, voter_id, details)
        VALUES ('double_vote_attempt', v_voter_id, jsonb_build_object('reason', 'has_voted_already_true'));
        RETURN 'already_voted';
    END IF;

    IF v_code.id IS NULL OR v_code.state <> 'active' THEN
        RETURN 'invalid_session';
    END IF;

    UPDATE voter
    SET has_voted = true
    WHERE id = v_voter_id AND has_voted = false;

    GET DIAGNOSTICS v_rows_flipped = ROW_COUNT;
    IF v_rows_flipped = 0 THEN
        RETURN 'already_voted';
    END IF;

    -- 7. Insert one selection row per position (UUIDv4 id, no voter reference, no timestamp)
    FOR v_item IN SELECT * FROM jsonb_array_elements(p_ballot)
    LOOP
        INSERT INTO selection (
            id,
            election_id,
            position_id,
            choice_id
        ) VALUES (
            gen_random_uuid(),
            v_election.id,
            (v_item->>'position_id')::uuid,
            (v_item->>'choice_id')::uuid
        );
    END LOOP;

    -- 8. Mark session complete and voting_code used
    UPDATE voter_session
    SET state = 'complete'
    WHERE id = v_locked_session.id AND state = 'active';

    UPDATE voting_code
    SET state = 'used'
    WHERE id = v_code.id AND state = 'active';

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION cast_vote(bytea, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION cast_vote(bytea, jsonb) TO voter_app;

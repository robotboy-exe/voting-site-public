-- db/migrations/0006a_sender_close_serialization.sql
-- A-03: batch start and code issuance take the election row FOR SHARE and refuse after close.
-- Mark-sent and mark-failed remain allowed after close so in-flight batches can record outcomes.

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

    -- A-03: take the election row FOR SHARE so close's FOR UPDATE waits for in-flight starts,
    -- and a start that arrives after close commits observes status='closed' under the lock.
    SELECT * INTO v_election FROM election LIMIT 1 FOR SHARE;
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
    v_election election%ROWTYPE;
    v_email text;
    v_has_voted boolean;
    v_code_id uuid;
    v_record_id uuid;
    v_daily_cap integer;
    v_used_count integer;
BEGIN
    -- Sender-specific transaction serialization for concurrent issuance and quota enforcement.
    PERFORM pg_advisory_xact_lock(hashtext('sender_issuance_quota_lock'));

    -- A-03: take the election row FOR SHARE and revalidate non-closed status before writing.
    SELECT * INTO v_election FROM election LIMIT 1 FOR SHARE;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    IF v_election.status = 'closed' THEN
        RETURN jsonb_build_object('status', 'election_closed');
    END IF;

    v_daily_cap := v_election.daily_send_cap;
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

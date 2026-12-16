-- db/migrations/0031_sender_state_machine.sql
-- T165: Persistent batch recipient reservation, running-batch reservation membership,
-- duplicate/replayed issuance prevention, boundary-exact stale predicate, and crash recovery.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. Schema update: allow code_id to be NULL on unissued reservations in send_record
--------------------------------------------------------------------------------

ALTER TABLE send_record ALTER COLUMN code_id DROP NOT NULL;

-- Ensure at most one pending send_record per voter at any time
CREATE UNIQUE INDEX IF NOT EXISTS send_record_voter_pending_uniq
    ON send_record(voter_id)
    WHERE status = 'pending';

-- Fast lookup for batch reservation membership
CREATE INDEX IF NOT EXISTS send_record_batch_voter_idx
    ON send_record(batch_id, voter_id);

--------------------------------------------------------------------------------
-- 2. sender_start_batch: persistent reservation and boundary-exact cleanup
--------------------------------------------------------------------------------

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
      AND started_at <= clock_timestamp() - interval '2 hours';

    -- Refuse starting a new batch if an active batch is currently running
    IF EXISTS (
        SELECT 1 FROM send_batch
        WHERE status = 'running'
    ) THEN
        RETURN jsonb_build_object('status', 'batch_already_running');
    END IF;

    -- 1. Void any codes whose send_record has been pending for >= 2 hours and mark failed.
    -- Lock send_record and voting_code rows FOR UPDATE to serialize with concurrent send / issue.
    -- Canonical boundary-exact predicate: COALESCE(vc.issued_at, sb.started_at) <= clock_timestamp() - interval '2 hours'
    FOR rec IN
        SELECT sr.id AS send_record_id, sr.code_id
        FROM send_record sr
        JOIN send_batch sb ON sb.id = sr.batch_id
        LEFT JOIN voting_code vc ON vc.id = sr.code_id
        WHERE sr.status = 'pending'
          AND sr.sent_at IS NULL
          AND COALESCE(vc.issued_at, sb.started_at) <= clock_timestamp() - interval '2 hours'
        FOR UPDATE OF sr
    LOOP
        IF rec.code_id IS NOT NULL THEN
            UPDATE voting_code
            SET state = 'void'
            WHERE id = rec.code_id AND state = 'active';
        END IF;

        UPDATE send_record
        SET status = 'failed', failure_note = 'stale_pending'
        WHERE id = rec.send_record_id AND status = 'pending';
    END LOOP;

    -- 2. Quota check: sent in last 24h + pending not stale (< 2h old)
    -- Boundary-exact predicate: COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours'
    SELECT count(*)::integer INTO v_sent_last_24h
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
       OR (
           sr.status = 'pending'
           AND COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours'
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

    -- 4. Select eligible voters and persistently reserve each recipient in send_record
    WITH eligible_voters AS (
        SELECT v.id, v.email
        FROM voter v
        WHERE v.has_voted = false
          AND NOT EXISTS (
              SELECT 1 FROM voting_code vc
              WHERE vc.voter_id = v.id AND vc.state = 'active'
          )
          AND NOT EXISTS (
              SELECT 1 FROM send_record sr
              JOIN send_batch sb ON sb.id = sr.batch_id
              LEFT JOIN voting_code vc ON vc.id = sr.code_id
              WHERE sr.voter_id = v.id
                AND (
                    (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
                    OR
                    (sr.status = 'pending' AND COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours')
                )
          )
        ORDER BY v.matric_number
        LIMIT v_fetch_limit
    ),
    inserted_reservations AS (
        INSERT INTO send_record (batch_id, voter_id, email, status, code_id)
        SELECT v_batch_id, ev.id, ev.email, 'pending', NULL
        FROM eligible_voters ev
        RETURNING voter_id, email
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object('voter_id', ir.voter_id, 'email', ir.email)), '[]'::jsonb)
    INTO v_voters
    FROM inserted_reservations ir;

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

--------------------------------------------------------------------------------
-- 3. sender_issue_code: reservation membership, replay prevention, quota gate
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION sender_issue_code(p_batch_id uuid, p_voter_id uuid, p_code_hmac bytea)
RETURNS jsonb
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_election election%ROWTYPE;
    v_batch send_batch%ROWTYPE;
    v_rec send_record%ROWTYPE;
    v_has_voted boolean;
    v_code_id uuid;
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

    -- Validate batch existence and active running state
    SELECT * INTO v_batch FROM send_batch WHERE id = p_batch_id FOR SHARE;
    IF v_batch.id IS NULL THEN
        RETURN jsonb_build_object('status', 'batch_not_found');
    END IF;
    IF v_batch.status <> 'running' OR v_batch.started_at <= clock_timestamp() - interval '2 hours' THEN
        RETURN jsonb_build_object('status', 'batch_not_running');
    END IF;

    -- Total quota committed (sent in rolling 24h + all active pending reservations)
    SELECT count(*)::integer INTO v_used_count
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
       OR (
           sr.status = 'pending'
           AND COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours'
       );

    -- Check running-batch reservation membership
    SELECT * INTO v_rec
    FROM send_record
    WHERE batch_id = p_batch_id AND voter_id = p_voter_id
    FOR UPDATE;

    IF v_rec.id IS NULL THEN
        -- If quota is already full, return quota_exceeded; otherwise not_reserved
        IF v_used_count >= v_daily_cap THEN
            RETURN jsonb_build_object('status', 'quota_exceeded');
        END IF;
        RETURN jsonb_build_object('status', 'not_reserved');
    END IF;

    -- For a reserved voter, check if quota was over-allocated
    IF v_used_count > v_daily_cap THEN
        RETURN jsonb_build_object('status', 'quota_exceeded');
    END IF;

    IF v_rec.code_id IS NOT NULL THEN
        -- Prevent duplicate/replayed issuance for the same batch recipient
        RETURN jsonb_build_object('status', 'already_issued');
    END IF;

    IF v_rec.status <> 'pending' THEN
        RETURN jsonb_build_object('status', 'not_pending');
    END IF;

    -- Validate voter participation status
    SELECT has_voted INTO v_has_voted
    FROM voter WHERE id = p_voter_id;

    IF v_has_voted IS NULL THEN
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

    -- Update the persistent reservation with the issued code ID
    UPDATE send_record
    SET code_id = v_code_id
    WHERE id = v_rec.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'code_id', v_code_id,
        'send_record_id', v_rec.id
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_issue_code(uuid, uuid, bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 4. sender_finish_batch: clean terminal transition and unissued cleanup
--------------------------------------------------------------------------------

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

    -- Clean up any unissued pending reservations in this batch so they do not orphan voters
    -- or consume quota now that the batch has reached terminal status.
    UPDATE send_record
    SET status = 'failed',
        failure_note = 'unissued'
    WHERE batch_id = p_batch_id
      AND status = 'pending'
      AND code_id IS NULL;

    RETURN 'ok';
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_finish_batch(uuid, text, text) TO admin_app;

--------------------------------------------------------------------------------
-- 5. sender_quota_status: unified boundary-exact predicate
--------------------------------------------------------------------------------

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

    SELECT count(*)::integer, min(sr.sent_at)
    INTO v_sent_last_24h, v_oldest_sent
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE (sr.status = 'sent' AND sr.sent_at >= clock_timestamp() - interval '24 hours')
       OR (
           sr.status = 'pending'
           AND COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours'
       );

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

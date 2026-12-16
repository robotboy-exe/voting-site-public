-- db/migrations/0038_sender_quota_reset.sql
-- T191: Correct sender quota reset calculations and quota status display for pending reservations

--------------------------------------------------------------------------------
-- 1. sender_quota_status: compute window_resets_at taking into account both
--    sent records (expiry at sent_at + 24 hours) and the oldest active pending
--    reservation (expiry at COALESCE(vc.issued_at, sb.started_at) + 2 hours).
--    Also return sent_count and reserved_count separately.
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
    v_reserved_active integer;
    v_used_quota integer;
    v_remaining integer;
    v_oldest_sent timestamptz;
    v_oldest_pending_active timestamptz;
    v_resets_at timestamptz;
BEGIN
    SELECT daily_send_cap INTO v_cap FROM election LIMIT 1;
    IF v_cap IS NULL THEN
        v_cap := 300;
    END IF;

    -- Count sent in last 24h and oldest sent_at
    SELECT count(*)::integer, min(sr.sent_at)
    INTO v_sent_last_24h, v_oldest_sent
    FROM send_record sr
    WHERE sr.status = 'sent'
      AND sr.sent_at >= clock_timestamp() - interval '24 hours';

    -- Count active pending reservations (< 2h old) and oldest reservation timestamp
    SELECT count(*)::integer, min(COALESCE(vc.issued_at, sb.started_at))
    INTO v_reserved_active, v_oldest_pending_active
    FROM send_record sr
    JOIN send_batch sb ON sb.id = sr.batch_id
    LEFT JOIN voting_code vc ON vc.id = sr.code_id
    WHERE sr.status = 'pending'
      AND COALESCE(vc.issued_at, sb.started_at) > clock_timestamp() - interval '2 hours';

    v_used_quota := v_sent_last_24h + v_reserved_active;
    v_remaining := v_cap - v_used_quota;
    IF v_remaining < 0 THEN
        v_remaining := 0;
    END IF;

    -- Compute window_resets_at: earliest time when at least one quota slot frees up
    IF v_used_quota > 0 THEN
        IF v_oldest_sent IS NOT NULL AND v_oldest_pending_active IS NOT NULL THEN
            v_resets_at := LEAST(v_oldest_sent + interval '24 hours', v_oldest_pending_active + interval '2 hours');
        ELSIF v_oldest_sent IS NOT NULL THEN
            v_resets_at := v_oldest_sent + interval '24 hours';
        ELSIF v_oldest_pending_active IS NOT NULL THEN
            v_resets_at := v_oldest_pending_active + interval '2 hours';
        ELSE
            v_resets_at := clock_timestamp();
        END IF;
    ELSE
        v_resets_at := clock_timestamp();
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'sent_last_24h', v_used_quota,
        'sent_count', v_sent_last_24h,
        'reserved_count', v_reserved_active,
        'cap', v_cap,
        'remaining', v_remaining,
        'window_resets_at', v_resets_at
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION sender_quota_status() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sender_quota_status() TO admin_app;

--------------------------------------------------------------------------------
-- 2. admin_sender_status: separate sent and reserved counts in status model
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_sender_status(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_election election%ROWTYPE;
    v_quota jsonb;
    v_last_batch send_batch%ROWTYPE;
    v_codes_issued integer;
    v_codes_active integer;
    v_codes_used integer;
    v_codes_void integer;
    v_codes_sent integer;
    v_codes_pending integer;
    v_codes_failed integer;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    v_quota := sender_quota_status();

    SELECT * INTO v_last_batch
    FROM send_batch
    ORDER BY started_at DESC, id DESC
    LIMIT 1;

    SELECT count(*)::integer INTO v_codes_issued
    FROM voting_code
    WHERE kind = 'email';

    SELECT count(*)::integer INTO v_codes_active
    FROM voting_code
    WHERE kind = 'email' AND state = 'active';

    SELECT count(*)::integer INTO v_codes_used
    FROM voting_code
    WHERE kind = 'email' AND state = 'used';

    SELECT count(*)::integer INTO v_codes_void
    FROM voting_code
    WHERE kind = 'email' AND state = 'void';

    SELECT count(*)::integer INTO v_codes_sent
    FROM send_record
    WHERE status = 'sent';

    SELECT count(*)::integer INTO v_codes_pending
    FROM send_record
    WHERE status = 'pending';

    SELECT count(*)::integer INTO v_codes_failed
    FROM send_record
    WHERE status = 'failed';

    RETURN jsonb_build_object(
        'status', 'ok',
        'roster_frozen', v_election.roster_frozen,
        'initial_voter_count', v_election.initial_voter_count,
        'voter_count', COALESCE(v_election.voter_count, (SELECT count(*)::integer FROM voter)),
        'codes_issued', v_codes_issued,
        'codes_active', v_codes_active,
        'codes_used', v_codes_used,
        'codes_void', v_codes_void,
        'codes_sent', v_codes_sent,
        'codes_pending', v_codes_pending,
        'codes_failed', v_codes_failed,
        'last_batch_id', v_last_batch.id,
        'last_batch_status', v_last_batch.status,
        'last_batch_started_at', v_last_batch.started_at,
        'last_batch_finished_at', v_last_batch.finished_at,
        'last_batch_recipient_count', v_last_batch.recipient_count,
        'last_batch_note', v_last_batch.note,
        'sent_last_24h', v_quota->'sent_last_24h',
        'sent_count', v_quota->'sent_count',
        'reserved_count', v_quota->'reserved_count',
        'cap', v_quota->'cap',
        'remaining', v_quota->'remaining',
        'window_resets_at', v_quota->'window_resets_at',
        'quota', v_quota,
        'server_time', clock_timestamp()
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_sender_status(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_sender_status(bytea) TO admin_app;

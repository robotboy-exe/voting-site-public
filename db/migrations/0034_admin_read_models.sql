-- db/migrations/0034_admin_read_models.sql
-- T170: Named EXECUTE-only admin read models for the current ballot,
-- every actual election setting, and privacy-safe aggregate sender/batch status.
-- Created by schema_owner.

--------------------------------------------------------------------------------
-- 1. admin_get_ballot: full ballot hierarchy (positions and choices)
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_get_ballot(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_election election%ROWTYPE;
    v_positions jsonb;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    SELECT coalesce(jsonb_agg(
        jsonb_build_object(
            'id', p.id,
            'title', p.title,
            'display_order', p.display_order,
            'choices', (
                SELECT coalesce(jsonb_agg(
                    jsonb_build_object(
                        'id', c.id,
                        'label', c.label,
                        'is_abstain', c.is_abstain,
                        'display_order', c.display_order
                    )
                    ORDER BY c.display_order, c.id
                ), '[]'::jsonb)
                FROM choice c
                WHERE c.position_id = p.id
            )
        )
        ORDER BY p.display_order, p.id
    ), '[]'::jsonb)
    INTO v_positions
    FROM position p
    WHERE p.election_id = v_election.id;

    RETURN jsonb_build_object(
        'status', 'ok',
        'ballot_frozen', v_election.ballot_frozen,
        'ballot_hash', v_election.ballot_hash,
        'position_count', jsonb_array_length(v_positions),
        'positions', v_positions
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_get_ballot(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_get_ballot(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 2. admin_get_settings: every actual setting, configured official window, and schedule
--------------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION admin_get_settings(p_admin_session_hash bytea)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_check jsonb;
    v_election election%ROWTYPE;
BEGIN
    v_check := internal_admin_check(p_admin_session_hash, false);
    IF v_check->>'status' <> 'ok' THEN
        RETURN v_check;
    END IF;

    SELECT * INTO v_election FROM election LIMIT 1;
    IF v_election.id IS NULL THEN
        RETURN jsonb_build_object('status', 'no_election');
    END IF;

    RETURN jsonb_build_object(
        'status', 'ok',
        'election_status', v_election.status,
        'session_minutes', v_election.session_minutes,
        'grace_minutes', v_election.grace_minutes,
        'max_wrong_attempts', v_election.max_wrong_attempts,
        'cooldown_minutes', v_election.cooldown_minutes,
        'helpdesk_code_minutes', v_election.helpdesk_code_minutes,
        'admin_idle_minutes', v_election.admin_idle_minutes,
        'step_up_minutes', v_election.step_up_minutes,
        'dispute_window_days', v_election.dispute_window_days,
        'daily_send_cap', v_election.daily_send_cap,
        'turnout_audience', v_election.turnout_audience,
        'results_audience', v_election.results_audience,
        'official_opens_at', v_election.official_opens_at,
        'official_window_minutes', v_election.official_window_minutes,
        'official_grace_minutes', v_election.official_grace_minutes,
        'official_closes_at',
            v_election.official_opens_at +
            (v_election.official_window_minutes || ' minutes')::interval,
        'automatic_close_at',
            v_election.official_opens_at +
            ((v_election.official_window_minutes + v_election.official_grace_minutes) || ' minutes')::interval,
        'scheduled_opens_at', v_election.scheduled_opens_at,
        'window_minutes', v_election.window_minutes,
        'roster_frozen', v_election.roster_frozen,
        'ballot_frozen', v_election.ballot_frozen
    );
END;
$$;

REVOKE EXECUTE ON FUNCTION admin_get_settings(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_get_settings(bytea) TO admin_app;

--------------------------------------------------------------------------------
-- 3. admin_sender_status: privacy-safe aggregate sender and batch status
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

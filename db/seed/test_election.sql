-- db/seed/test_election.sql
-- Seed script for test database (voting_dev or voting_probe).
-- Creates a draft election, 3 positions with candidate-only choices,
-- and 50 voters from test_roster.csv.
-- Intended for test environments only. Never run on production!

DO $$
DECLARE
    v_election_id uuid;
    v_pos_pres uuid;
    v_pos_vp uuid;
    v_pos_sec uuid;
    i integer;
    v_matric text;
    v_name text;
    v_email text;
    v_scheduled_opens_at timestamptz;
BEGIN
    -- 1. Create singleton election if not exists
    SELECT id INTO v_election_id FROM election LIMIT 1;
    IF v_election_id IS NULL THEN
        v_scheduled_opens_at := date_trunc('second', clock_timestamp() + interval '1 hour');
        INSERT INTO election (
            name,
            status,
            window_minutes,
            session_minutes,
            max_wrong_attempts,
            cooldown_minutes,
            helpdesk_code_minutes,
            admin_idle_minutes,
            step_up_minutes,
            dispute_window_days,
            daily_send_cap,
            scheduled_opens_at
        ) VALUES (
            'Student Union General Election 2026 (Test)',
            'draft',
            480,
            20,
            5,
            15,
            15,
            15,
            5,
            14,
            300,
            v_scheduled_opens_at
        ) RETURNING id INTO v_election_id;
    END IF;

    -- 2. Positions and Choices
    IF NOT EXISTS (SELECT 1 FROM position WHERE election_id = v_election_id) THEN
        -- Position 1: President
        INSERT INTO position (election_id, title, display_order)
        VALUES (v_election_id, 'President', 1)
        RETURNING id INTO v_pos_pres;

        INSERT INTO choice (position_id, label, display_order) VALUES
            (v_pos_pres, 'Alice Johnson', 1),
            (v_pos_pres, 'Bob Smith', 2);

        -- Position 2: Vice President (screen group 1, shared with General Secretary; President is ungrouped)
        INSERT INTO position (election_id, title, display_order, screen_group)
        VALUES (v_election_id, 'Vice President', 2, 1)
        RETURNING id INTO v_pos_vp;

        INSERT INTO choice (position_id, label, display_order) VALUES
            (v_pos_vp, 'Carol Danvers', 1),
            (v_pos_vp, 'David Miller', 2);

        -- Position 3: General Secretary
        INSERT INTO position (election_id, title, display_order, screen_group)
        VALUES (v_election_id, 'General Secretary', 3, 1)
        RETURNING id INTO v_pos_sec;

        INSERT INTO choice (position_id, label, display_order) VALUES
            (v_pos_sec, 'Eva Green', 1),
            (v_pos_sec, 'Frank Castle', 2);
    END IF;

    -- 3. Populate 50 test voters
    FOR i IN 1..50 LOOP
        v_matric := 'RUN/2026/' || lpad(i::text, 4, '0');
        v_name := 'Synthetic Voter ' || lpad(i::text, 4, '0');
        -- Dormant column: roster import and additions no longer set it. The test seed keeps a
        -- synthetic value only so the dormant sender functions' tests still have an address.
        v_email := 'voter' || lpad(i::text, 4, '0') || '@example.edu';

        INSERT INTO voter (matric_number, name, email, has_voted)
        VALUES (v_matric, v_name, v_email, false)
        ON CONFLICT (matric_number) DO NOTHING;
    END LOOP;

END $$;

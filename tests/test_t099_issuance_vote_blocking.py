import json
import psycopg
from helpers import force_open_election
from app.security import generate_session_token

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def test_t099_matric_login_and_cast_vote_do_not_touch_dormant_codes():
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SET voting.purge_identifying_data = 'active';")
            cur.execute("""
                DELETE FROM reconciliation_addendum;
                TRUNCATE send_record, send_batch, selection, voter_session, voting_code,
                         security_event, admin_action, choice, position, voter;
                DELETE FROM election;
            """)
            with open("db/seed/test_election.sql", "r") as f:
                cur.execute(f.read())
            force_open_election(cur)
            cur.execute("SELECT matric_number FROM voter LIMIT 1;")
            matric = cur.fetchone()[0]

    _, tok_hash = generate_session_token()
    with psycopg.connect(VOTER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT voter_login(%s, NULL, %s);", (matric, tok_hash))
            assert cur.fetchone()[0]["status"] == "ok"

            cur.execute("SELECT voter_ballot(%s);", (tok_hash,))
            ballot = cur.fetchone()[0]
            valid_ballot = [
                {"position_id": p["id"], "choice_id": p["choices"][0]["id"]}
                for p in ballot["positions"]
            ]

            cur.execute("SELECT cast_vote(%s, %s::jsonb);", (tok_hash, json.dumps(valid_ballot)))
            assert cur.fetchone()[0] == "ok"

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM voting_code;")
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT state FROM voter_session WHERE token_hash = %s;", (tok_hash,))
            assert cur.fetchone()[0] == "complete"

import pytest
import psycopg
from helpers import force_open_election, force_close_election

OWNER_URL = "postgresql://schema_owner@localhost:5432/voting_dev?host=/tmp"
VOTER_URL = "postgresql://voter_app@localhost:5432/voting_dev?host=/tmp"


def reset_dev_db():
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


def test_reporting_turnout_and_results_lifecycle():
    # T218: reporting is dormant, so the functions' own behaviour is exercised through
    # schema_owner. The role's inertness is asserted separately below.
    reset_dev_db()

    # 1. While open: reporting_turnout works, reporting_results returns not_closed
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # reporting_turnout works
            cur.execute("SELECT reporting_turnout();")
            turnout = cur.fetchone()[0]
            assert turnout["status"] == "ok"
            assert turnout["registered"] == 50
            assert turnout["voted"] == 0
            assert "server_time" in turnout

            # reporting_results refused before close
            cur.execute("SELECT reporting_results();")
            res = cur.fetchone()[0]
            assert res["status"] == "not_closed"

    # 2. After close: reporting_results returns tally and redacted reconciliation
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_close_election(cur)

    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT reporting_results();")
            res = cur.fetchone()[0]
            assert res["status"] == "ok"
            assert "tally" in res
            assert "reconciliation" in res
            assert res["tally"]["status"] == "ok"
            assert res["reconciliation"]["status"] == "ok"
            # Never contains identifying addendum data
            assert "addendum" not in res
            assert "payload" not in res["reconciliation"]


def test_reporting_results_refuses_in_writing_transaction():
    reset_dev_db()
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            force_open_election(cur)
            force_close_election(cur)

    # In a writing transaction, reporting_results returns refused_writing_transaction
    # (Testing with owner role since reporting role cannot write)
    with psycopg.connect(OWNER_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Force assignment of transaction id
            cur.execute("SELECT txid_current();")
            cur.execute("SELECT reporting_results();")
            res = cur.fetchone()[0]
            assert res["status"] == "refused_writing_transaction"
            conn.rollback()


def test_reporting_role_holds_no_application_function_grant():
    """T218: reporting is dormant and holds no EXECUTE on any application function."""
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')'
                FROM pg_proc p
                JOIN pg_namespace n ON n.oid = p.pronamespace
                LEFT JOIN pg_depend d ON d.objid = p.oid AND d.deptype = 'e'
                WHERE n.nspname = 'public' AND d.objid IS NULL
                  AND has_function_privilege('reporting', p.oid, 'EXECUTE')
                ORDER BY 1;
            """)
            assert cur.fetchall() == []

            # The formerly granted functions are named explicitly, so a regression names itself.
            for signature in (
                "public_election_info()",
                "reporting_turnout()",
                "reporting_results()",
                "get_tally()",
                "get_reconciliation()",
                "get_reconciliation_addendum(bytea)",
                "cast_vote(bytea, jsonb)",
                "admin_status(bytea)",
            ):
                cur.execute(
                    "SELECT has_function_privilege('reporting', %s::regprocedure, 'EXECUTE');",
                    (signature,),
                )
                assert cur.fetchone()[0] is False, signature

            cur.execute("""
                SELECT c.relname, priv
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public'
                CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'),
                                   ('TRUNCATE'), ('REFERENCES')) AS t(priv)
                WHERE c.relkind IN ('r', 'p')
                  AND has_table_privilege('reporting', c.oid, priv);
            """)
            assert cur.fetchall() == []
            cur.execute("""
                SELECT c.relname
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public'
                WHERE c.relkind = 'S'
                  AND (has_sequence_privilege('reporting', c.oid, 'USAGE')
                       OR has_sequence_privilege('reporting', c.oid, 'SELECT')
                       OR has_sequence_privilege('reporting', c.oid, 'UPDATE'));
            """)
            assert cur.fetchall() == []

-- scripts/restore_compare.sql
--
-- The comparisons that contracts/operations.md ("Backups and restore") requires of a scratch
-- restore, run by scripts/restore_scratch.sh as the PostgreSQL superuser against the scratch
-- database only. Output is one `key=value` line per fact, and every value is a count or a fixed
-- status word. Nothing here selects, prints or interpolates a name, matric number, picture path,
-- candidate label or ballot content.
--
--   * the restored get_tally() per-position counts equal the certified tally_snapshot payload;
--   * the picture references (image_path, image_sha256) are listed separately by the caller,
--     which hashes the digest-named files; this file only counts them.
--
-- get_tally() is called as admin_app, the role the admin console uses, so a restore that lost a
-- grant shows up here as a tally that cannot be read.

SELECT 'election_rows=' || count(*) FROM election;
SELECT 'election_status=' || COALESCE(max(status::text), 'none') FROM election;
SELECT 'snapshot_rows=' || count(*) FROM tally_snapshot;
SELECT 'voter_rows=' || count(*) FROM voter;
SELECT 'voted_rows=' || count(*) FROM voter WHERE has_voted;
SELECT 'selection_rows=' || count(*) FROM selection;
SELECT 'picture_refs=' || count(*) FROM choice WHERE image_path IS NOT NULL;

SET ROLE admin_app;
SELECT get_tally()::text AS live_tally \gset
RESET ROLE;

SELECT 'tally_status=' || COALESCE((:'live_tally'::jsonb) ->> 'status', 'none');

WITH live AS (
    SELECT p ->> 'title' AS title, c ->> 'label' AS label, (c ->> 'votes')::bigint AS votes
    FROM jsonb_array_elements((:'live_tally'::jsonb) -> 'positions') AS p,
         jsonb_array_elements(p -> 'choices') AS c
), snap AS (
    SELECT p ->> 'title' AS title, c ->> 'label' AS label, (c ->> 'votes')::bigint AS votes
    FROM tally_snapshot t,
         jsonb_array_elements(t.payload -> 'positions') AS p,
         jsonb_array_elements(p -> 'choices') AS c
)
SELECT 'tally_counts=' || (SELECT count(*) FROM live)
    || E'\nsnapshot_counts=' || (SELECT count(*) FROM snap)
    || E'\ntally_votes=' || COALESCE((SELECT sum(votes) FROM live), 0)
    || E'\nsnapshot_votes=' || COALESCE((SELECT sum(votes) FROM snap), 0)
    || E'\ntally_mismatches=' || (SELECT count(*)
                                  FROM live FULL JOIN snap USING (title, label)
                                  WHERE live.votes IS DISTINCT FROM snap.votes);

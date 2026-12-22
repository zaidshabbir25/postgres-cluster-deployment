-- Put the cluster back as it was.
--
-- Run whatever happened above: the schema is replicated, so one left behind
-- is left behind on every node.
SET client_min_messages = warning;

SELECT 'drop_ddl_sent|' || (count(*) = 1)::text
FROM (SELECT spock.replicate_ddl(
          'DROP SCHEMA IF EXISTS snowflake_regress CASCADE')) AS sent;

SELECT 'schema_gone_locally|' ||
       (to_regnamespace('snowflake_regress') IS NULL)::text;

DO $$
DECLARE
    deadline timestamptz := clock_timestamp() + interval '60 seconds';
    pending  int;
BEGIN
    LOOP
        SELECT count(*) INTO pending
        FROM spock.node n
        JOIN spock.node_interface i ON i.if_nodeid = n.node_id
        CROSS JOIN LATERAL dblink(i.if_dsn,
            'SELECT to_regnamespace(''snowflake_regress'') IS NOT NULL')
            AS remote(still_there boolean)
        WHERE n.node_name <> current_setting('snowflake_regress.node')
          AND remote.still_there;

        EXIT WHEN pending = 0;
        IF clock_timestamp() > deadline THEN
            RAISE EXCEPTION 'the schema is still on % peer(s)', pending;
        END IF;
        PERFORM pg_sleep(0.25);
    END LOOP;
END $$;

SELECT 'schema_gone_everywhere|true';

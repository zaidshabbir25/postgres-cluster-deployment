-- Do ids minted on every node at the same time stay unique once they meet?
--
-- The question snowflake exists to answer. Every node inserts a thousand rows
-- into one table keyed by snowflake.nextval(), the peers in the background
-- while this node does the same, and then every node must hold all of them.
-- With a plain sequence each node would hand out 1, 2, 3 and the rows would
-- collide on arrival.
--
-- Everything lives in the snowflake_regress schema, which this case creates
-- and the last one drops.
SET client_min_messages = warning;

-- One row per statement comes back.
SELECT 'schema_ddl_sent|' || bool_and(result)::text
FROM spock.replicate_ddl(ARRAY[
    'DROP SCHEMA IF EXISTS snowflake_regress CASCADE',
    'CREATE SCHEMA IF NOT EXISTS snowflake_regress',
    'CREATE TABLE snowflake_regress.ids (
         id bigint PRIMARY KEY DEFAULT snowflake.nextval(),
         minted_by text NOT NULL,
         n int NOT NULL)'
]) AS sent(result);

-- Wait for the table, then put it in the default set wherever automatic DDL
-- replication has not already: a row only leaves a node on which its table is
-- in a set, and every node writes here.
DO $$
DECLARE
    peer     record;
    deadline timestamptz := clock_timestamp() + interval '60 seconds';
    there    boolean;
    add_sql  text := 'SELECT count(spock.repset_add_table(''default'', '
                     '''snowflake_regress.ids''))::int WHERE NOT EXISTS ('
                     'SELECT 1 FROM spock.tables WHERE nspname = '
                     '''snowflake_regress'' AND relname = ''ids'' '
                     'AND set_name IS NOT NULL)';
BEGIN
    EXECUTE add_sql;
    FOR peer IN
        SELECT n.node_name, i.if_dsn
        FROM spock.node n
        JOIN spock.node_interface i ON i.if_nodeid = n.node_id
                                   AND i.if_name = n.node_name
        WHERE n.node_name <> current_setting('snowflake_regress.node')
        ORDER BY n.node_name
    LOOP
        LOOP
            SELECT r.there INTO there FROM dblink(peer.if_dsn,
                'SELECT to_regclass(''snowflake_regress.ids'') IS NOT NULL')
                AS r(there boolean);
            EXIT WHEN there;
            IF clock_timestamp() > deadline THEN
                RAISE EXCEPTION 'the table never reached %', peer.node_name;
            END IF;
            PERFORM pg_sleep(0.25);
        END LOOP;
        PERFORM * FROM dblink(peer.if_dsn, add_sql) AS r(added int);
    END LOOP;
END $$;

SELECT 'table_is_on_every_node|true';

-- Send to every peer without waiting, insert here, then collect.
DO $$
DECLARE
    peer    record;
    fill    text := 'INSERT INTO snowflake_regress.ids (minted_by, n) '
                    'SELECT %L, g FROM generate_series(1, 1000) g';
BEGIN
    FOR peer IN
        SELECT n.node_name, i.if_dsn
        FROM spock.node n
        JOIN spock.node_interface i ON i.if_nodeid = n.node_id
                                   AND i.if_name = n.node_name
        WHERE n.node_name <> current_setting('snowflake_regress.node')
    LOOP
        PERFORM dblink_connect('sf_' || peer.node_name, peer.if_dsn);
        PERFORM dblink_send_query('sf_' || peer.node_name,
                                  format(fill, peer.node_name));
    END LOOP;

    EXECUTE format(fill, current_setting('snowflake_regress.node'));

    FOR peer IN
        SELECT n.node_name FROM spock.node n
        WHERE n.node_name <> current_setting('snowflake_regress.node')
    LOOP
        PERFORM * FROM dblink_get_result('sf_' || peer.node_name)
            AS r(status text);
        PERFORM dblink_disconnect('sf_' || peer.node_name);
    END LOOP;
END $$;

SELECT 'every_node_inserted|true';

-- Every row on every node. A collision leaves a count short for good.
DO $$
DECLARE
    deadline timestamptz := clock_timestamp() + interval '60 seconds';
    want     int := 1000 * current_setting('snowflake_regress.node_count')::int;
    here     int;
    short    text;
BEGIN
    LOOP
        SELECT count(*) INTO here FROM snowflake_regress.ids;
        SELECT string_agg(n.node_name || ' has ' || remote.held, ', ')
          INTO short
        FROM spock.node n
        JOIN spock.node_interface i ON i.if_nodeid = n.node_id
        CROSS JOIN LATERAL dblink(i.if_dsn,
            'SELECT count(*)::int FROM snowflake_regress.ids')
            AS remote(held int)
        WHERE n.node_name <> current_setting('snowflake_regress.node')
          AND remote.held <> want;

        EXIT WHEN here = want AND short IS NULL;
        IF clock_timestamp() > deadline THEN
            RAISE EXCEPTION 'expected % rows on every node: here %, %',
                            want, here, coalesce(short, 'peers complete');
        END IF;
        PERFORM pg_sleep(0.25);
    END LOOP;
END $$;

SELECT 'every_row_on_every_node|true';

SELECT 'each_nodes_ids_carry_one_node_id|' || bool_and(ids = 1)::text
FROM (SELECT count(DISTINCT snowflake.get_node(id)) AS ids
      FROM snowflake_regress.ids GROUP BY minted_by) AS per_node;

SELECT 'no_two_nodes_share_a_node_id|' ||
       (count(DISTINCT snowflake.get_node(id)) = count(DISTINCT minted_by))::text
FROM snowflake_regress.ids;

SELECT 'ids_increase_within_a_node|' || bool_and(id > before)::text
FROM (SELECT id, lag(id) OVER (PARTITION BY minted_by ORDER BY n) AS before
      FROM snowflake_regress.ids) AS ordered
WHERE before IS NOT NULL;

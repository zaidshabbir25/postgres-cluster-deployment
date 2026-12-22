-- Does every node have a snowflake identity of its own?
--
-- Two nodes sharing a snowflake.node value can mint the same id, and nothing
-- detects it until two rows collide. The id is read out of one each node has
-- just minted, not out of its settings: that is the value that matters.
--
-- The aggregate lines are fixed, so they can have an expected file. Anything
-- naming a specific node is emitted only when that node is wrong.
SET client_min_messages = warning;

SELECT 'every_peer_was_asked|' ||
       (count(*) = current_setting('snowflake_regress.node_count')::int - 1)::text
FROM spock.node n
JOIN spock.node_interface i ON i.if_nodeid = n.node_id
                           AND i.if_name = n.node_name
WHERE n.node_name <> current_setting('snowflake_regress.node');

-- Spock warns that a temporary table will not be replicated, which is the
-- point of one. Errors still print.
SET client_min_messages = error;
CREATE TEMP TABLE identities AS
SELECT current_setting('snowflake_regress.node')::text AS node_name,
       coalesce(nullif(current_setting('snowflake.node', true), ''), '0')::int
           AS node_id
UNION
SELECT n.node_name::text, remote.node_id
FROM spock.node n
JOIN spock.node_interface i ON i.if_nodeid = n.node_id
CROSS JOIN LATERAL dblink(i.if_dsn,
    'SELECT coalesce(nullif(current_setting(''snowflake.node'', true), ''''), ''0'')::int')
    AS remote(node_id int)
WHERE n.node_name <> current_setting('snowflake_regress.node');
SET client_min_messages = warning;

SELECT 'every_node_has_a_valid_id|' ||
       bool_and(node_id BETWEEN 1 AND 1023)::text FROM identities;

SELECT 'node_ids_are_distinct|' ||
       (count(DISTINCT node_id) = count(*))::text FROM identities;

-- Detail, only when there is something to explain.
SELECT 'DISAGREES|' || node_name || '|snowflake.node=' || node_id
FROM identities
WHERE node_id NOT BETWEEN 1 AND 1023
   OR node_id IN (SELECT node_id FROM identities
                  GROUP BY node_id HAVING count(*) > 1)
ORDER BY 1;

SELECT 'every_peer_mints_as_itself|' || (count(*) = 0)::text
FROM spock.node n
JOIN spock.node_interface i ON i.if_nodeid = n.node_id
CROSS JOIN LATERAL dblink(i.if_dsn,
    'SELECT snowflake.get_node(snowflake.nextval()) '
    '= current_setting(''snowflake.node'')::int')
    AS remote(as_itself boolean)
WHERE n.node_name <> current_setting('snowflake_regress.node')
  AND remote.as_itself IS NOT TRUE;

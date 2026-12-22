-- Is snowflake installed and identified on the node we are connected to, and
-- does it mint ids as that node?
--
-- snowflake.node is invalid until it is set, and nextval() raises until then,
-- so a node that was never given an id fails here and not at the first INSERT
-- of an application.
SET client_min_messages = warning;

SELECT 'snowflake_installed|' || (count(*) = 1)::text
FROM pg_extension WHERE extname = 'snowflake';

SELECT 'dblink_installed|' || (count(*) = 1)::text
FROM pg_extension WHERE extname = 'dblink';

SELECT 'node_id_is_set|' ||
       (coalesce(nullif(current_setting('snowflake.node', true), ''), '0')::int
        BETWEEN 1 AND 1023)::text;

SELECT 'id_carries_this_node_id|' ||
       (snowflake.get_node(snowflake.nextval())
        = current_setting('snowflake.node')::int)::text;

-- The clock inside the id is this server's, give or take the call itself.
SELECT 'id_carries_the_time|' ||
       (abs(extract(epoch FROM clock_timestamp())
            - snowflake.get_epoch(snowflake.nextval())) < 60)::text;

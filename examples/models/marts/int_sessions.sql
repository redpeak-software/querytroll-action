{{ config(materialized='table', snowflake_warehouse='TRANSFORM_M') }}

WITH ranked AS (
  SELECT session_id, started_at
  FROM raw.sessions
  ORDER BY started_at DESC
)
SELECT session_id FROM ranked

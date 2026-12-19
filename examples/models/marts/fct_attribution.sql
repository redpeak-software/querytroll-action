{{ config(materialized='table', snowflake_warehouse='TRANSFORM_M') }}

SELECT o.id, c.channel
FROM raw.orders o
CROSS JOIN raw.campaigns c
WHERE o.created_at >= CURRENT_DATE - 1

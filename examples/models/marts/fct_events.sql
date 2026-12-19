{{ config(materialized='incremental', snowflake_warehouse='CORE_L') }}

SELECT event_id, user_id, event_date
FROM {{ source('app', 'events') }}

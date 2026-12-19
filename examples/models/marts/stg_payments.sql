{{ config(materialized='table', snowflake_warehouse='DEV_XS') }}

SELECT id, amount FROM raw.payments

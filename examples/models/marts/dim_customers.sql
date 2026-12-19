{{ config(materialized='table', snowflake_warehouse='BUILD_XL') }}

SELECT id, region FROM raw.customers

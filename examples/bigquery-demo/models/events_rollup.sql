{{ config(materialized='table') }}
with recent as (
  select *
  from {{ source('raw', 'events') }}
  order by event_date
)
select recent.*, r.region_name
from recent cross join {{ source('raw', 'regions') }} as r

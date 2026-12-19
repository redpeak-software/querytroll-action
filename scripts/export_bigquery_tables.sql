SELECT table_catalog, table_schema, table_name,
       total_logical_bytes, total_rows, total_partitions
FROM `region-us`.INFORMATION_SCHEMA.TABLE_STORAGE
WHERE NOT deleted
  AND table_type = 'BASE TABLE'
ORDER BY table_catalog, table_schema, table_name;

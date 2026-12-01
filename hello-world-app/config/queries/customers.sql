-- All rows from the Hello World sample table.
-- queryKey = "customers" (filename without .sql)
SELECT
  id,
  customer_name,
  province,
  account_type,
  balance_cad
FROM fins_canada_catalog.dummy.hello_world_customers
ORDER BY id;

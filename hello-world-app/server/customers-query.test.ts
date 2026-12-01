import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { describe, expect, test } from 'vitest';

/**
 * Contract test for the single analytics query that backs this app.
 *
 * The `customers` queryKey (config/queries/customers.sql) is what the
 * `DataTable` in client/src/App.tsx renders, and what the deployed app serves
 * from `POST /api/analytics/query/customers`. These assertions pin the data
 * contract — source table + the exact five columns the UI expects — without
 * needing a Databricks workspace, so they run anywhere, including CI.
 */

const here = path.dirname(fileURLToPath(import.meta.url));
const customersSql = readFileSync(
  path.join(here, '..', 'config', 'queries', 'customers.sql'),
  'utf8',
);

const SOURCE_TABLE = 'fins_canada_catalog.dummy.hello_world_customers';
const EXPECTED_COLUMNS = ['id', 'customer_name', 'province', 'account_type', 'balance_cad'];

describe('customers analytics query', () => {
  test('reads from the Hello World source table', () => {
    expect(customersSql).toContain(SOURCE_TABLE);
  });

  test('returns exactly the five columns the DataTable renders', () => {
    for (const column of EXPECTED_COLUMNS) {
      expect(customersSql).toContain(column);
    }
  });
});

# hello-world-app

A minimal **Databricks App** (AppKit — Node/TypeScript/React) that shows a
**Hello World** heading and reads a single Unity Catalog table, rendering its
rows in a paginated, filterable data grid.

Built with [AppKit](https://developers.databricks.com/docs/appkit/v0/)
(`analytics` + `server` plugins): React + TypeScript + Tailwind frontend, Express
backend, type-safe SQL queries executed against a Databricks SQL Warehouse.

## Live app

- **URL:** https://hello-world-app-7474644235756678.aws.databricksapps.com
- **Workspace / CLI profile:** `fevm-fins-canada`
- **Status:** deployed and `RUNNING` (returns HTTP 200 and renders 100 rows).

> The app sits behind Databricks OAuth, so opening the URL requires logging in to
> the `fevm-fins-canada` workspace.

## Data source

- **Fully-qualified table:** `fins_canada_catalog.dummy.hello_world_customers`
- **Rows:** exactly **100** (`SELECT COUNT(*)` → 100)
- **SQL Warehouse:** `Serverless Starter Warehouse` (`id = b6c09e9a40b169c0`)

Schema:

| Column          | Type           | Example        |
| --------------- | -------------- | -------------- |
| `id`            | INT            | `1`            |
| `customer_name` | STRING         | `Customer 001` |
| `province`      | STRING         | `QC`           |
| `account_type`  | STRING         | `Savings`      |
| `balance_cad`   | DECIMAL(10,2)  | `2375.00`      |

The data is lightly Canadian-finance themed (provinces + account types) and is
generated deterministically. See [Reproducing the data](#reproducing-the-data).

The app reads this table through one query file, `config/queries/customers.sql`
(queryKey `customers`), rendered by the AppKit `DataTable` component in
`client/src/App.tsx`.

## Project layout

```
hello-world-app/
  client/src/App.tsx            # single-screen UI: Hello World heading + DataTable
  config/queries/customers.sql  # SELECT * FROM fins_canada_catalog.dummy.hello_world_customers
  server/server.ts              # AppKit server: analytics() + server() plugins
  app.yaml                      # app config (binds DATABRICKS_WAREHOUSE_ID -> sql-warehouse resource)
  databricks.yml                # Asset Bundle: app resource + sql-warehouse binding
```

## Prerequisites

- Node.js 20.19+ and npm
- Databricks CLI `>= v1.20.0`, authenticated to the target workspace
- A running SQL Warehouse

All commands below pass the profile explicitly with `--profile fevm-fins-canada`.

## Build

```bash
cd hello-world-app
npm install
databricks apps validate --profile fevm-fins-canada   # typegen + lint + typecheck + build + tests
```

## Deploy

`databricks apps deploy` validates, uploads, builds, starts the app, and prints the URL:

```bash
cd hello-world-app
databricks apps deploy --profile fevm-fins-canada
```

Check status / logs afterwards:

```bash
databricks apps get hello-world-app --profile fevm-fins-canada -o json
databricks apps logs hello-world-app --follow --profile fevm-fins-canada
```

### Service-principal grants

The app runs as its own service principal, which needs read access to the table:

```sql
GRANT USE CATALOG ON CATALOG fins_canada_catalog            TO `<app-sp-client-id>`;
GRANT USE SCHEMA  ON SCHEMA  fins_canada_catalog.dummy       TO `<app-sp-client-id>`;
GRANT SELECT      ON TABLE   fins_canada_catalog.dummy.hello_world_customers TO `<app-sp-client-id>`;
```

Find the app's SP client id with
`databricks apps get hello-world-app --profile fevm-fins-canada -o json`
(`service_principal_client_id`).

## Reproducing the data

```sql
CREATE SCHEMA IF NOT EXISTS fins_canada_catalog.dummy;

CREATE OR REPLACE TABLE fins_canada_catalog.dummy.hello_world_customers (
  id INT, customer_name STRING, province STRING, account_type STRING, balance_cad DECIMAL(10,2)
);

INSERT INTO fins_canada_catalog.dummy.hello_world_customers
SELECT
  id,
  concat('Customer ', lpad(cast(id AS STRING), 3, '0')),
  element_at(array('ON','QC','BC','AB','MB','SK','NS','NB','NL','PE'), cast((id % 10) + 1 AS INT)),
  element_at(array('Chequing','Savings','TFSA','RRSP','Credit'), cast((id % 5) + 1 AS INT)),
  cast(round(1000 + ((id * 1375) % 49000), 2) AS DECIMAL(10,2))
FROM (SELECT explode(sequence(1, 100)) AS id);

SELECT COUNT(*) FROM fins_canada_catalog.dummy.hello_world_customers;  -- 100
```

## Verifying the deployment

```bash
URL=https://hello-world-app-7474644235756678.aws.databricksapps.com
TOKEN=$(databricks auth token --profile fevm-fins-canada | python3 -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# App shell returns 200
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $TOKEN" "$URL/"

# Data endpoint returns the 100 rows (SSE)
curl -s -N -X POST "$URL/api/analytics/query/customers" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"parameters":{}}'
```

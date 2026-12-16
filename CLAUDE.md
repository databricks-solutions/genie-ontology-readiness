# Genie Ontology Readiness — Deployment Instructions

A **customer-deployable** Databricks App that assesses a workspace's maturity for
**Genie Ontology / Unity Catalog Business Semantics**, explains each capability
(technical + business value), recommends best practices, and generates tailored
enablement + adoption plans via the customer's **own Foundation Model API**.

It **reads the existing environment** (Unity Catalog `information_schema`, system
tables, Genie/Domains REST). It does **not** seed demo data. Full-stack app:
**FastAPI** backend + **React/Vite** frontend, deployed with **Databricks Asset
Bundles** + `post_deploy.py`.

> **Product accuracy:** Genie Ontology is the *learned* enterprise context layer
> (gated / Private Preview) built on top of the customer's *governed* UC Business
> Semantics (metric views, Pages, domains — largely GA). The foundation
> **feeds** the ontology. The app never positions the learned layer as GA.

## Prerequisites

- **Databricks workspace** with Unity Catalog (a serverless workspace is recommended).
- **Databricks CLI 0.287+** — `databricks --version`.
- **Authenticated profile**: `databricks auth login --host <workspace-url> --profile <name>`.
- **Node.js 18+** and **Python 3.11** with `pip install "databricks-sdk>=0.36.0"`.
- A **SQL Warehouse** (its `id` is needed for assessment queries).

## Deployment

The default path is the **Databricks Apps UI, deploying from this Git repo**. Create a custom
app, set the Git reference to a release tag and the source code path to `app`, add the resources
`sql-warehouse` and (optionally) `lakebase-db`, then deploy. The steps are in the
[README](./README.md) (**Quick start**). `lakebase-db` can be a Lakebase **Autoscaling** database (the
default for a new one; `valueFrom` gives its endpoint name) or a **Provisioned** instance
(`valueFrom` gives its host). `app/server/lakebase_client.py` handles both with no extra setting.

The app config is one file, `app/app.yaml`. It is committed and holds no workspace values. A Git
deploy uses it as committed. `valueFrom` binds `DATABRICKS_WAREHOUSE_ID` to `sql-warehouse` and
`LAKEBASE_HOST` to `lakebase-db`. `app/package.json` runs the frontend build on deploy.

One advanced path writes its settings into a copy of `app/app.yaml`, never into the repo: the CLI
scripts (`scripts/post_deploy.py`, with `bundle deploy` for a first install and `INFRA=true`). It
reuses the deployed app's settings, in this order: the value you set, the deployed value, the
release default (an app deployed from Git with no custom `env_vars` has the release defaults). It
prints a table of settings and sources. It stops before any change if the deployed config cannot be
read, or if the run would detach/repoint existing Lakebase history (turn it off, switch an
Autoscaling app to a Provisioned instance, or point it at another database/branch). These
detach/repoint stops hold even under `RESET_SETTINGS=true`, which re-renders the other settings
from the release defaults but never silently detaches or moves an attached Autoscaling history
database. An already-attached Autoscaling app is upgraded by REUSING its deployed branch + database
resource (so a non-default database, e.g. one created in the Apps UI, still upgrades); only a
genuine explicit override to a different branch stops. The logic is in
`scripts/deploy_settings.py`. The notebook installer was removed: it could not upgrade apps deployed
from Git or use Autoscaling Lakebase.

**Lakebase: Autoscaling (default) vs Provisioned (legacy).** With `USE_LAKEBASE=true` and no
`LAKEBASE_INSTANCE_NAME`, `post_deploy.py` takes the **Autoscaling** branch — now the default and
fully automated. It idempotently creates-or-reuses the project / branch / endpoint / database and
the app SP's Postgres role (`role_id` = `gor-<sp>`, starts with a letter; `postgres_role` = the SP
client-id UUID), resolves the database's real underscore Postgres name, renders `LAKEBASE_ENDPOINT_NAME`
+ `LAKEBASE_DATABASE` + `LAKEBASE_USER` into the published `app.yaml`, attaches the `lakebase-db`
resource itself via `apps update --json` with the `postgres` shape (`{branch, database,
permission: CAN_CONNECT_AND_CREATE}`) — so **no manual `apps update`** is needed — grants the SP, and
restarts via `apps deploy`. Ordering is fixed: edit app.yaml → `bundle deploy` → `bundle run` →
`apps update` (attach) → grant → `apps deploy`; the attach runs after `bundle deploy` because
`bundle deploy` reconciles resources from `databricks.yml` (which omits `lakebase-db`) and would
otherwise strip it. **Provisioned** is legacy and runs only when `LAKEBASE_INSTANCE_NAME` is set.
**The `databricks-postgres` trap:** an Autoscaling database's hyphenated *resource id* (e.g.
`databricks-postgres`) is NOT its Postgres name; the actual name is the underscore form
(`databricks_postgres`, from `databricks postgres get-database <resource> -o json` →
`.status.postgres_database`). Rendering the hyphenated id fails pool init with
`database "databricks-postgres" does not exist`, so the script always renders the resolved
underscore name into `LAKEBASE_DATABASE`.

The history tables live in `public` for existing installs, and in schema `genie_ontology_readiness` for a new database (chosen at startup in `app/server/history_schema.py`). A Lakebase error at startup turns history off; the app still runs.
Lakebase history is per user (keyed by the `X-Forwarded-Email` identity Databricks Apps inject) and
survives redeploys. Never run `bundle destroy`, and never drop the history database.

The app reads its own identity from the runtime: `DATABRICKS_CLIENT_ID` is the Lakebase user, and
the `lakebase-db` resource gives the database and instance when the settings do not. The grant SQL
for the app's service principal is served at `GET /api/setup/grants`.

**Cutting a release:** write the version into `app/VERSION` (for example `1.4.0`), commit it, then
tag the commit (`v1.4.0`). A Git deploy has no `.git`, so it reads this file for `GOR_VERSION`.

The environment is a bundle **target** (`-t dev` default, `stg`, `prod`) for the CLI path. Each target
has a fixed app name, pinned in `databricks.yml`. There is no `--var app_name`.

**Internal deploys (maintainers).** The GOR apps on the internal workspace are deployed by jobs in
the separate `gor-deploy-automation` bundle, with the same Apps Git deploy customers use. Never deploy
them by hand.

- **dev:** run the stg job with `target=dev ref=<branch or tag> force=true` to test a branch.
- **stg:** follows `main` every 5 minutes.
- **prod:** deploys the latest release nightly at 08:00 UTC. To ship, cut a release.
- **Fresh install test:** dev/stg/prod are long-lived apps that already have their resources, so a
  redeploy never tests a first install. That gap hid #134. For any change that touches setup,
  resources, Lakebase or permissions, also run the `gor_fresh_install` job with `ref=<branch>`. It
  follows README → First install on a NEW app with a NEW Lakebase Autoscaling project, checks that
  an assessment saves to history, and deletes both.

Scores are a deterministic function of the technical findings, so repeated runs on the same
workspace are directly comparable **for a given identity and scope**. Each snapshot records its
scope (catalogs, schemas, workspace filter); the "Readiness over time" trend plots only runs with
the same scope, and Compare warns when two runs differ. Under OBO the findings reflect the viewing
user's grants, so signals gated behind grants a viewer lacks (notably the workspace-wide Adoption
system tables) can read lower for a restricted viewer than for the SP — use `FORCE_SP=true` when you
need a single, viewer-independent workspace-wide score.

## Contributor previews (sanctioned isolated path)

Use `scripts/preview.sh` to test your PR branch in **any workspace you target**. This is the
sanctioned exception to the “never deploy by hand” rule for the shared dev/stg/prod apps and to the
no-destroy rule for their history. A preview is a **full Databricks Apps deploy of `gor-pr-<slug>`
straight from a Git ref** (the PR branch, source path `app`), so the Apps platform builds the
frontend **server-side** on deploy (CLAUDE.md: "app/package.json runs the frontend build on
deploy") — **no local Node/npm, no local `app/frontend/dist`, no Python deps, and no bundle**.
Previews are per-slug isolated (the app NAME `gor-pr-<slug>`; there is no shared bundle/Terraform
state to leak). **Per-PR Lakebase history is on by default**: a single dedicated, long-lived
Lakebase Autoscaling project (`--lakebase-project` / `PREVIEW_LAKEBASE_PROJECT`, default
`gor-previews`) is created-or-reused, and each preview gets its own copy-on-write **branch** off it
(`gor-pr-<slug>`, with its own database + read-write endpoint). The `lakebase-db` resource is
attached in the Autoscaling `postgres` shape and the committed `app.yaml` (`USE_LAKEBASE: auto` +
`LAKEBASE_HOST valueFrom: lakebase-db`) turns history on — the script renders NO app.yaml, so the
running app resolves the endpoint, the underscore Postgres database name, and the user from the
attached resource itself (the `databricks-postgres` underscore-name trap stays a runtime concern,
never rendered here). The app SP's Postgres role (`gor-<sp>`, `postgres_role` = the SP UUID) is
created on the branch so the SP can log in and CREATE-and-own its history schema on the fresh
database. Pass `--no-lakebase` (or `PREVIEW_LAKEBASE=off`) for a stateless **deploy** (only the
dedicated SQL warehouse resource, no `lakebase-db`; any already-attached `lakebase-db` is detached,
so opt-out and failed-provision redeploys never leave history silently on). Lakebase setup is
**failure-isolated**: any error (provision, attach, or role) degrades to a stateless app — the git
deploy still runs and the app still reaches RUNNING. The resource attach + SP role both happen
BEFORE compute starts (so the start-time git auto-deploy container already has its role).

**Per-PR dedicated SQL warehouse (required).** Each preview provisions its **OWN** isolated
serverless warehouse named `gor-pr-<slug>` (the same name as the app) instead of borrowing a shared
one — so a preview is never throttled by, and never contends with, another project's warehouse
(the failure that motivated this: a borrowed Small warehouse couldn't even start a 90-day
`system.access.audit` scan). On deploy the warehouse is **created-or-reused** by exact name (never
duplicated), serverless `PRO`, a single small cluster (`--warehouse-size` / `PREVIEW_WAREHOUSE_SIZE`,
default `Small`), with a short idle `auto_stop` (`--warehouse-auto-stop-mins` /
`PREVIEW_WAREHOUSE_AUTO_STOP_MINS`, default `10`), created with `--no-wait` (it auto-starts on the
first query). Its id is attached as the `sql-warehouse` resource. The managed create also sets a
durable **ownership tag** on the warehouse — `tags.custom_tags` `{gor_preview_managed:
gor-pr-<slug>}` — which is the authoritative proof the tool created it (see teardown below). Unlike
Lakebase (which degrades to stateless), a warehouse is **required**: a managed-create failure with
no bring-your-own id **fails the deploy** with an actionable error, before the app is created (so
there is no half-built app) — `_resolve_deploy_warehouse` / `_create_preview_warehouse`. The
create-or-reuse read **fails closed** on an unreadable warehouse inventory (`_list_warehouses`
raises rather than mistaking a transient list error for "none exist" and creating a duplicate).
**Bring-your-own override:** `WAREHOUSE_ID=<existing warehouse id>` uses that warehouse as-is and
the tool then **never creates or deletes** it — the BYO path issues no create/update call, so a BYO
warehouse never carries the ownership tag. On destroy, the per-PR warehouse is reaped **only when
BOTH its name is exactly `gor-pr-<slug>` AND it carries the `gor_preview_managed` ownership tag**
(both re-read via `warehouses get`), discovered from the app's attached `sql-warehouse` resource or,
if the app is gone, by name. The tag — not the name — is the ownership signal: a BYO/shared/leftover
warehouse whose name merely **collides** with `gor-pr-<slug>` lacks the tag and is **left intact**.
Idempotent (tolerates already-gone); an unreadable inventory during discovery is non-fatal (warns,
leaves it for a later re-run) — `_find_preview_warehouse` / `_delete_preview_warehouse`.

You need permission to deploy Databricks Apps, to **create SQL warehouses** (unless you bring your
own via `WAREHOUSE_ID`), and — for history — to create Lakebase projects/branches; plus CLI
authentication and the branch pushed to the repo (Databricks clones it to build). Resolving the
branch from `--pr` needs `gh` installed + authenticated; otherwise pass `--branch` (and `--git-url`
for a fork):

```bash
# A dedicated gor-pr-<slug> warehouse is created automatically (needs create-warehouse permission):
bash scripts/preview.sh deploy --profile <your-profile> --pr 159
# …or bring your own existing warehouse (then never created or deleted by the tool):
WAREHOUSE_ID=<your-warehouse-id> bash scripts/preview.sh deploy --profile <your-profile> --pr 159
# Tear down (same workspace + deploying identity) — also deletes the dedicated gor-pr-<slug> warehouse:
bash scripts/preview.sh destroy --profile <your-profile> --pr 159 --yes
```

Deploy points the app at the Git ref via `databricks apps create`/`deploy` (`git_repository` +
`git_source`), triggers the server-side build, grants the all-users group `CAN_USE`, and prints the
URL. The **Git branch** defaults to the PR head for `--pr` (via `gh pr view`), else the current
checked-out branch; override with `--branch`. The **slug** (app name) comes from `--pr`, `--slug`,
or a sanitized current branch (`[a-z0-9-]`, start/end alphanumeric, ≤23 chars). The repo URL for
`--pr` is the PR's head repository (fork PRs deploy from the fork), else the `origin` remote
(`--git-url` / `--git-provider` override). If `gor-pr-<slug>` already exists, the deploy reads its
config and reconciles: it redeploys the requested branch when repo/provider/warehouse match, and
otherwise stops with an actionable error (no git source → legacy bundle preview, or a different
repo/warehouse → destroy and redeploy) rather than proceeding with stale config or failing
opaquely. This path does NOT use `post_deploy.py` or the DABs bundle — there is no preview bundle
target, no `app/frontend/dist` artifact, and no local build (the Lakebase branching helpers mirror
`post_deploy.py`'s create-or-reuse/role/underscore-name logic natively on preview.py's own `_run`
seam rather than importing it, so dev/stg/prod behaviour is unchanged). Destroy deletes the app,
**ALWAYS reaps the per-PR Lakebase branch + its database** (discovered from the app's `lakebase-db`
resource, else derived from the slug) — **never the shared project** — **and reaps the per-PR
`gor-pr-<slug>` SQL warehouse** (discovered from the app's `sql-warehouse` resource, else by name) —
but **only a warehouse carrying the `gor_preview_managed` ownership tag**, so a shared or
bring-your-own warehouse is **never** deleted even if its name collides. Both reaps are idempotent
(tolerate already-gone); the branch reap is guarded to a `gor-pr-<slug>` branch and the warehouse
reap to name + ownership tag. `--no-lakebase` is deploy-only; destroy reaps the branch and warehouse
regardless so neither leaks. It prompts for confirmation unless `--yes` (alias `--auto-approve`) is
passed (required for unattended/agent teardown).

`--profile` overrides `DATABRICKS_PROFILE`; if both are absent, normal CLI default auth applies,
including `DATABRICKS_HOST` with credentials. No workspace or profile is built in. Optional env:
`GIT_CREDENTIAL_ID` (a Databricks Git-credential id if the repo needs clone auth; a public repo
usually does not); `SHARE_GROUP` (all-users group to grant, default `account users`; empty to skip);
`PREVIEW_LAKEBASE_PROJECT` (dedicated Lakebase project, default `gor-previews`); `PREVIEW_LAKEBASE=off`
(stateless); `WAREHOUSE_ID` (bring your own warehouse instead of the dedicated one — never created
or deleted); `PREVIEW_WAREHOUSE_SIZE` (dedicated-warehouse size, default `Small`);
`PREVIEW_WAREHOUSE_AUTO_STOP_MINS` (dedicated-warehouse idle auto-stop, default `10`). The preview
runs the **committed** `app.yaml` (history turns on from the attached
`lakebase-db` resource + the committed `USE_LAKEBASE: auto`; `ASSESS_CATALOGS` / `GENIE_SPACE_ID` use
their committed defaults — commit changes on your branch to customize). Automatic catalog/system
grants are skipped for previews, so restricted data is reported as unavailable; an admin can apply
the app's `/api/setup/grants` SQL separately if needed. Always run `destroy` when finished. See
`bash scripts/preview.sh --help` for inputs.

## Auth: on-behalf-of-user by default, service-principal fallback

The assessment runs **on-behalf-of-user (OBO)** by default, falling back to the
app **service principal (SP)** whenever OBO isn't available or a specific read
can't succeed as the viewer.

**On-behalf-of-user (OBO):** if the workspace admin enables **user authorization**
(Public Preview) and the app carries the `sql` user scope, Databricks forwards the
viewer's token in `x-forwarded-access-token`. The app then runs **every** signal —
both `information_schema`/tags **and** the system-table signals
(`system.access.audit`, `system.query.history`, `system.access.table_lineage`) — as
the **logged-in user**, so the assessment reflects what that user can see. The
policy lives in `sql_client.execute_sql`:

1. `force_sp=True` → **SP-only override** (no OBO attempt); used for reads the OBO
   token can't do — the Genie REST API (not covered by the `sql` scope) and
   Lakebase credential minting.
2. Otherwise, when a forwarded token is present, the read runs **OBO**; if it
   fails (e.g. the viewer lacks a system-table grant the SP holds) it
   **transparently falls back to the SP** rather than dropping the signal.
3. With no forwarded token (OBO disabled, scheduled/unattended, local dev), the
   read runs as the **SP** directly.

**Deploy-time override:** set `FORCE_SP=true` (env in `app/app.yaml`, or
`export FORCE_SP=true` before `post_deploy.py`) to force **SP-only mode** — the
app never attempts OBO and runs every read as the service principal, even when
user authorization is enabled. Use it to guarantee consistent workspace-wide
system-table signals (e.g. Adoption) independent of the viewer's grants; the SP
must then hold the read grants. Default is `false` (OBO-first with SP fallback).

So the SP still needs the grants below to cover the unattended path and the
fallback; under OBO with a fully-granted viewer the SP need not be granted.

Enabling the scope: `user_api_scopes: [sql, genie]` is declared in `databricks.yml`, but
`bundle deploy` only applies it on app **create** — on an already-created app set it
with `databricks apps update <name> --json '{"name":"<name>","user_api_scopes":["sql","genie"],
"resources":[...]}'` (preserve the warehouse resource). The `genie` scope is used **only**
by the opt-in live Genie-MCP answer-quality probe (`PROBE_GENIE_MCP`, see below); the
regular Genie pillar is counted from `system.access.audit` only and never calls the Genie
REST API on the user's behalf. `BROWSE` on a catalog is the least-privilege grant for
metadata-only visibility (viewer or SP).

**Live Genie-MCP answer-quality probe (pillar 5, opt-in, diagnostic-only — #91).** With
`PROBE_GENIE_MCP=true` (env in `app.yaml`, default `false`), the **deferred** Genie
enrichment phase asks up to a few of each standalone agent's **own** sample/benchmark
questions against that agent's **per-agent managed MCP server**
(`POST /api/2.0/mcp/genie/{space_id}`). The server exposes two tools per space —
`query_space_<space_id>` and `poll_response_<space_id>` — and the probe selects the
`query_space_*` tool (never the poll tool) and passes the question as the `query` argument.
It records **only** structure-derived booleans/counts/latency per question: **answered**
(HTTP 200 + a valid JSON-RPC result with `isError` not truthy and non-empty content),
**tool-level failure** (`isError`), and transport/protocol **unavailable** (non-2xx /
JSON-RPC top-level error / missing result envelope / timeout) — the last kept **separate**
from a measured result so a mere timeout never reads as "0 answered". It deliberately does
**not** derive SQL-generated / clarification (no reliable field in the envelope, and
scanning answer content would risk the exact data exposure we must avoid). It is pure
diagnostics: the results live in `metrics.mcp_probe` + the drill-down and **never** feed
`genie_usage_score` or the pillar score (the audit-based score is already delivered before
enrichment runs; `app/server/assessment/genie_mcp.py`). Each agent is probed
**on-behalf-of the viewer first, SP fallback** (the shared
`identity.run_obo_with_sp_fallback`), bounded (≤`_MAX_INSPECT` agents, ≤3 questions/agent,
concurrency + per-call timeout + an overall wall-clock budget — child tasks are cancelled
and awaited in a `finally` so a cancelled/timed-out phase leaves nothing running), and
**failure-isolated** — a per-agent 401/403/404/timeout degrades that agent to
"unavailable / not assessed" and never aborts the others or the assessment. **Privacy:** no
answer text, structured value, or result-set data is ever logged, persisted, or returned —
only the derived booleans/counts/latency. **Prerequisites:** the `genie` user scope (above); the workspace's
Genie **Managed MCP preview** enabled; and `CAN_EDIT` on an agent for its sample/benchmark
questions to be readable (no CAN_EDIT → that agent is "not assessed (no accessible
questions)"). When off, the app makes **zero** MCP calls and behaves exactly as before.

`scripts/setup_app_permissions.py` (called by `post_deploy.py`) grants the SP:

- `USE CATALOG`/`USE SCHEMA`/`SELECT` on `system.information_schema`, `system.access`, `system.query`
- `USE CATALOG`/`USE SCHEMA`/`SELECT` on each assessed catalog

For an **org-wide** assessment, an account admin can instead grant at the metastore
level. If the SP can't read `system.information_schema`, the app automatically
falls back to reading each accessible catalog's own `information_schema` (only
catalog-level SELECT is needed). Pillars whose data the SP can't read degrade
gracefully to "not available" plus a self-assessment fallback — they never crash
the app.

**Binding-aware catalog scoping.** When the run narrows to specific workspaces, the
catalog-metadata pillars *try* to auto-scope to the catalogs *bound* to those workspaces —
READ/READ_WRITE bindings plus OPEN catalogs — and the pre-run catalog filter shows an
access badge (RW / R / open) per catalog. This resolution runs through the Unity Catalog
catalog/bindings APIs via the Databricks SDK (`WorkspaceClient.catalogs.list()` and
`workspace_bindings.get_bindings("catalog", …)`, in `app/server/bindings.py`).
`accessible_catalogs()` builds its client through `server.sdk_client.workspace_client()` with
**no `force_sp` and no SP retry**, so it uses whatever identity the app already has — the
forwarded viewer (OBO) token when present, otherwise the app SP — and that identity must
itself be **authorized for the UC catalog/bindings APIs**. Neither path is a guaranteed fix:

- **OBO** authorizes these reads only if the app carries a user scope that covers UC
  catalog/bindings **and** the viewer has metastore/catalog read. The app declares only
  the `sql` scope (`databricks.yml`), which does *not* authorize these UC REST calls, so a
  forwarded viewer token generally can't read them today.
- **SP metastore read** on catalogs/bindings helps only when the SP identity is the one
  used — no viewer token forwarded, or `FORCE_SP=true`. With an under-privileged viewer
  token forwarded, resolution still runs as that viewer and can fail despite the SP grant.

When the **top-level catalogs list** can't be read with the current identity,
`app/server/routes/catalogs.py` falls back to a **SQL-enumerated** catalog list
(`sql_enumerate_catalogs`, which needs only catalog-level `SELECT`) and returns
`available: false`; the filter then works as a **manual scope control** (no badges, no auto
scoping) and the UI shows a note. **Known limitation:** that `available: false` fallback and
notice cover only a failure to read the catalogs list. A failed per-catalog *bindings* read
is swallowed into an empty bindings list (`_bindings`), so the affected *isolated* catalog
is silently omitted from the scoped list while `available` stays `true` — no SQL fallback,
no notice. The assessment itself is unaffected. See the **Permissions required** section of
the [README](./README.md).

**Genie Agents (pillar 5):** Genie Agents have their own ACLs. The app needs
`CAN_RUN` on an agent to **list and count** it. Reading an agent's **curation
detail** (instructions, sample questions, example/verified SQL, functions,
benchmarks) comes from the agent's serialized definition, which Databricks gates
behind **`CAN_EDIT`** — so the per-agent curation breakdown is best-effort: the
app assesses whatever agents it can read and reports the rest as "curation not
assessed (needs CAN_EDIT)" rather than as uncurated. Granting an app SP
`CAN_EDIT` across every agent is a heavy ask; for a lighter footprint, grant
`CAN_RUN` (counts only) and rely on the self-assessment for curation depth, or
have an editor run the deep pass.

**Domains & UC Pages (pillar 6) — `MANAGE DISCOVER`:** the Domains pillar reads the
Discover **Domains** REST API, which needs account-level **`MANAGE DISCOVER`** on the app
service principal (a UI-only curator grant: Discover → ⋮ → Manage Domains → Permissions;
account/workspace admins hold it by default). Without it the pillar is **not scored** and is
left out of the overall score — domains are never guessed from tags. **UC Pages** (governed
business-concept definitions) are an **opt-in**, best-effort extra signal in the same pillar,
gated behind `ASSESS_UC_PAGES=true` (default `false`). When on, the app lists Pages via the
**Knowledge Pages List API** (`GET /api/2.0/knowledge/pages`, Beta) **as the service
principal** via `get_auth_headers(force_sp=True)` — the forwarded viewer token is `sql`-scoped
and can't call it — so it needs the **same `MANAGE DISCOVER`** grant. Reduced scope: List-API
signals only (published Pages, domain coverage, draft backlog); synonym/definition/freshness
are deferred (they need a per-Page `GET`). Graceful degradation distinguishes **unavailable**
(403 → an actionable MANAGE DISCOVER message; 404/incomplete → not scored) from a genuine
**zero** (a successful empty inventory → a "no published Pages" gap); an unreadable Pages API
is excluded from the pillar score, so it can **never lower** the pre-existing Domains score.
Neither `MANAGE DISCOVER` grant is auto-applied by the deploy scripts.

## Architecture

```
app/
  app.py                     — FastAPI entry (port from DATABRICKS_APP_PORT)
  app/app.yaml                — committed app config (Git deploy); the CLI renders a copy
  server/
    config.py                — SP/local auth, host resolution, env config; GOR_ADMIN_PRINCIPALS + is_admin()
    effective_config.py      — THE effective-config seam (#192): admin override → deployed env
                               default. The one accessor the runtime-adjustable behavior flags are
                               read through (FORCE_SP, ASSESS_UC_PAGES, PROBE_GENIE_MCP,
                               GENIE_ALLOW_SP_FALLBACK, GENIE_SPACE_ID, ASSESS_CATALOGS,
                               GOR_MAX_RUN_SECONDS, default model, BRAND_NAME), so UI, admin API,
                               the run path and the Genie/MCP interface agree. Deploy-time infra
                               settings stay import-time constants in config.py.
    admin_settings.py        — durable persistence of admin overrides in Lakebase (one
                               app/workspace-global table ontology_admin_settings), created from
                               start_history(); degrades gracefully (in-memory only) when off
    sql_client.py            — Statement Execution API
    genie_client.py          — Genie Conversation API (answer-quality test)
    lakebase_client.py       — optional history pool (Autoscaling or Provisioned lakebase-db);
                               reuses a credential while valid, minted before the connect;
                               lakebase_connection() retries only the connect (3 tries,
                               15 s each), never a statement
    snapshots.py             — optional assessment history (Lakebase)
    pillars.py               — canonical 7 readiness pillars + maturity model
    signal_spec.py           — per-pillar signal SQL/thresholds/gap text shared with the skill
    assessment/
      probes.py              — read-only SQL/REST probes (graceful degradation)
      scoring.py             — combine technical + self-assessment → scorecard
      runs.py                — background assessment runs + reconnectable SSE windows
                               (outlives the Apps proxy's ~300s stream cut); a run keeps
                               the starter's identity after the tab closes; one run per
                               user, one shared slot when there is no user; Stop cancels
                               the run's statements and saves nothing; run cap
                               GOR_MAX_RUN_SECONDS (default 3 h)
    content/library.py       — embedded technical+business enablement content
    content/accelerators.py  — runnable accelerators that lift a pillar's score
    content/methodology.py   — build methodology (5 phases); grounds the Plan LLM
    routes/
      config.py  admin.py  assess.py  content.py  plan.py  chat.py  genie.py  _shared.py
                               — admin.py serves GET/PUT /api/admin/settings (admin-guarded)
  frontend/                  — React + Vite + Tailwind (tabs: Assess/Plan/Learn/Admin)
scripts/
  post_deploy.py             — render app/app.yaml, grant SP, publish
  setup_app_permissions.py   — UC read grants for the app SP
  render_skill.py            — render skills/…/references from the App spec (--check in CI)
skills/genie-ontology-readiness/ — app-free Genie Code skill (generated regions: don't hand-edit)
databricks.yml               — DABs: app + sql-warehouse resource
```

## Readiness pillars (each scored 0-4)

Unity Catalog Foundation · Metadata Richness · Relationships & Modeling ·
Metrics · Genie Agents · Domains & Stewardship ·
Adoption & Activity. The overall score maps to a generic, engagement-neutral
readiness tier (Foundation building, Core foundation in place, Semantics and
Genie forming, Curated and validating, Ontology-ready), and the next-step
guidance is derived from the customer's actual pillar gaps rather than a fixed
per-tier agenda.

## Local development

```bash
# Backend (uses your CLI profile)
cd app
export DATABRICKS_CLI_PROFILE=<your-profile>
export DATABRICKS_WAREHOUSE_ID=<warehouse_id>
pip install -r requirements.txt
python app.py            # http://localhost:8000

# Frontend (proxies /api → :8000)
cd app/frontend && npm install && npm run dev   # http://localhost:3000
```

## Optional: snapshot history (Lakebase)

To trend readiness over time, set `USE_LAKEBASE=true` before `post_deploy.py`. With no
`LAKEBASE_INSTANCE_NAME`, the script takes the **Autoscaling** path (the default): it creates-or-reuses
the Autoscaling project / branch / endpoint / database and the app SP's Postgres role, attaches the
`lakebase-db` resource, and renders the endpoint + resolved underscore database name into the
published `app.yaml` (see the **Deployment** section's Autoscaling-vs-Provisioned note). The
**Provisioned** (legacy) path runs only when `LAKEBASE_INSTANCE_NAME` names an existing instance. In
the Apps UI, add a `lakebase-db` resource (Autoscaling or Provisioned) and the runtime resolves the
rest. The app creates its snapshot table on startup. The first CLI install needs a second `post_deploy.py`
run to finish the SP Postgres role, because the app's service principal id is known only after the app
is created.

## Branding for a customer

Apply the customer's brand per the `customer-branding/` convention: set
`BRAND_NAME`, and update the `--color-databricks-*` scale in the `@theme` block of
`app/frontend/src/index.css` to the customer's primary/secondary colors
before `npm run build`. Default is Databricks brand.

## Common issues

| Issue | Fix |
|-------|-----|
| Pillars show "not available" | Grant the app SP read access — re-run `scripts/setup_app_permissions.py`. |
| Assessment empty | Confirm `system.information_schema` is enabled and the SP has SELECT on target catalogs. |
| AI plan / chat returns an error | The workspace must have Foundation Model API / model serving enabled; check the selected model exists. |
| Metric views show 0 / "not available" | Metric view metadata depends on UC version; the self-assessment covers the semantic layer regardless. |
| App won't start | Ensure the app binds `DATABRICKS_APP_PORT`; `DATABRICKS_HOST` is scheme-less (handled in `config.py`). |
| Frontend not served | Run `npm run build` so `app/frontend/dist` exists before publishing. |
```

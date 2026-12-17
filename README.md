# Genie Ontology Readiness

A self-contained Databricks App that helps a customer **prepare for Genie Ontology**.
Deploy it into a workspace and it will:

- **Assess** the live environment and score maturity across the readiness pillars
  Genie Ontology depends on (Unity Catalog, metadata, relationships, metrics /
  metric views, Genie Agents, domains, adoption).
- **Explain** each capability from a **technical** and a **business** standpoint, with
  accurate GA / preview status.
- **Recommend** best practices for both technical enablement and business adoption.
- **Generate** a tailored, sequenced enablement + adoption plan and answer questions
  via an AI assistant — powered by the customer's **own Foundation Model API**.

The assessment is **read-only** and degrades gracefully when a signal isn't available.

> Genie Ontology is the *learned* enterprise context layer (gated preview) built on the
> customer's *governed* UC Business Semantics foundation (largely GA). Preparing for it =
> maturing that foundation. See `CLAUDE.md` for the product framing and full deploy steps.

## Walkthrough

The app has three tabs. Each walkthrough below is a short, sped-up screen capture.

### Assess — the 7-pillar readiness scorecard

Run a read-only assessment that scores your workspace across seven pillars, rolls up to a
0–100 readiness score and maturity stage, and expands each pillar to its signals and gaps.

With Lakebase history on, a run keeps going if you close the tab or reload the page. Open the app
again to see its progress, or the result when it finishes. Without history, keep the tab open:
the run stops within about a minute of the tab closing. Use **Stop** to end a run. A stopped run is not saved.
You can run one assessment at a time. If the app gets no signed-in user, all users share one slot per workspace: a second run is offered the one that is working, so anyone can open or stop it.

![Assess tab walkthrough: running the readiness assessment, viewing the overall score and pillar-maturity radar, and expanding a pillar to see its signals and gaps.](assets/assess-cuj.gif)

### Plan — a tailored action plan

Generate a prioritized, tactical action plan from a saved assessment — grounded in your real
scores and gaps and powered by your workspace's own Foundation Model API.

![Plan tab walkthrough: selecting an assessment and generating an AI action plan with prioritized recommendations, a suggested sequence, and example Genie use cases.](assets/plan-cuj.gif)

### Learn — enablement and accelerators

Explore each capability from a technical and a business angle, with best practices, downloadable
guides, and the public Databricks accelerators that raise each pillar's score.

![Learn tab walkthrough: browsing a capability's technical and business value, best practices, accelerators, and the downloadable AI-ready-semantics handbook.](assets/learn-cuj.gif)

### Admin — change assessment behavior without a redeploy

The **Admin** tab lets an administrator view and change the settings that only affect **how an
assessment behaves** — without editing `app.yaml` and redeploying. A saved **override** wins over
the **deployed default** (the value from the app's environment); a subsequent assessment reflects
the change immediately. Overrides are stored in the app's Lakebase database (the same persistence
history uses), so they **survive sessions and redeploys**. When Lakebase is off or unavailable the
panel still works but says so: edits apply for the running session only and are **not persisted**
(exactly how history degrades) — the app never crashes.

**Settings are classified in two groups.** `app/server/config.py` and
`scripts/deploy_settings.py` `KEYS` are the source of truth for what exists; the single
effective-config accessor that applies the precedence lives in `app/server/effective_config.py`
(read by the assessment run path, the admin API, and the Genie/MCP interface, so UI, API and runs
stay consistent).

| Runtime-adjustable (editable in the panel) | What it changes |
|---|---|
| `FORCE_SP` *(security-sensitive)* | SP-only vs OBO-first identity for every read |
| `GENIE_ALLOW_SP_FALLBACK` *(security-sensitive)* | whether a Genie read may fall back to the app SP |
| `PROBE_GENIE_MCP` | the opt-in, diagnostic-only live Genie-MCP answer-quality probe |
| `ASSESS_UC_PAGES` | the opt-in UC Knowledge Pages signal |
| `GENIE_SPACE_ID` | the Genie agent the pillar-5 answer-quality test targets |
| `ASSESS_CATALOGS` | the default catalog scope when the user selects none |
| `GOR_MAX_RUN_SECONDS` | the hard cap on one assessment run |
| default Plan/Chat model | the preferred Foundation Model API endpoint |
| `BRAND_NAME` | the brand shown in the app shell |

Deploy-time-only settings — Lakebase wiring (`USE_LAKEBASE`, host/endpoint/database/user/instance/SSL),
`WAREHOUSE_ID`, `WORKSPACE_ID`, `user_api_scopes`, resource bindings, `MAX_REQUEST_BYTES`, port,
`GOR_VERSION`, cloud/host/token — are **infra/auth/resource** values. They need a redeploy and are
shown **read-only, with a rationale**; the panel never exposes a secret value (the token is reported
by presence only).

**Who can edit.** Editing is admin-only, keyed to the same forwarded identity history uses. Set
`GOR_ADMIN_PRINCIPALS` (a comma-separated list of admin emails) in `app.yaml`/env to name the
administrators. This key is itself **deploy-time-only**, so the panel can never widen who
administers it — no privilege-escalation path. With no admins configured, a deployed app shows the
panel **read-only** for everyone (a safe default); local development (outside Databricks Apps) is
always treated as admin. The security-sensitive flags (`FORCE_SP`, `GENIE_ALLOW_SP_FALLBACK`) change
identity/fallback behavior and stay under this same admin gate.

The API is `GET /api/admin/settings` (effective values + per-setting source + classification) and
`PUT /api/admin/settings` (writes runtime-adjustable overrides; validates input; rejects deploy-time
and unknown keys; admin-guarded).

## Quick start

Deploy the app from this Git repo in the Databricks Apps UI. You do not need Node.js, npm,
the Databricks CLI or Python on your laptop. The Apps runtime builds the frontend during the
deploy. Docs: [Deploy a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/deploy)
and [Add resources to a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/resources).

### First install

1. **(Optional) Create a Lakebase database for history.** Either kind works:
   - **Autoscaling** (the default for a new Lakebase database): a project with a branch (for
     example `production`) and a database. The project's default database works.
   - **Provisioned**: an existing Lakebase instance, with a database for this app.

   Skip this step to run without history.
2. In the workspace, go to **Apps** → **+ Create app** → **Create a custom app**. Enter a name, for
   example `genie-ontology-readiness`. Under **Configure Git**, enter the repo URL
   `https://github.com/databricks-solutions/genie-ontology-readiness.git`. For **Git reference**,
   enter the latest release tag from the
   [Releases page](https://github.com/databricks-solutions/genie-ontology-readiness/releases),
   for example `v1.3.0`.
3. Click **+ Add resource** and add these:
   - **SQL warehouse**: key `sql-warehouse`, permission **Can use**. Choose your warehouse.
   - **Lakebase database** (only if you did step 1): key `lakebase-db`, permission **Can connect
     and create**. Choose the project, branch and database (Autoscaling), or the instance and
     database (Provisioned), from step 1. No other setting is needed for either kind.
4. Click **Create**. Then click **Deploy**, select **From Git**, and set **Source code path** to
   `app`. Click **Deploy**. Wait until the deployment finishes. Then check that the app status shows **Running**. A deployment can succeed while the app fails to start, so do not stop at "succeeded".
   If you added a Lakebase database, open the app: when it can't reach the database, the Assess
   page says **History is off**. Then check the `lakebase-db` resource and search the app logs
   for "Lakebase".
5. Run the GRANT SQL below once, as a user who can grant on the `system` schemas and on your
   catalogs. Replace `<app-service-principal-id>` with the app's service principal id. The app
   shows this id, and the full SQL, at `/api/setup/grants`. Without these grants, some signals
   show as not available. The app still runs.
6. Optional: if your workspace offers user authorization, enable the `sql` (and, for the opt-in live
   Genie-MCP probe in step 9, `genie`) user scopes for the app.
7. Optional: to count Discover domains and subdomains exactly, ask an **account admin** to grant the
   app's service principal `MANAGE DISCOVER`. Go to **Discover** → ⋮ → **Manage Domains** →
   **Permissions** → **Grant Permissions**. This grant is only in the UI, so it isn't in the SQL
   below. It is a curator permission: it also lets the service principal manage domains. Without it,
   the Domains pillar is not scored and is left out of the overall score. The **same** `MANAGE
   DISCOVER` grant also lets the app list **UC Pages** (see step 8).
8. Optional: to add **UC Pages** (governed business-concept definitions) as an extra Domains &
   Stewardship signal, set the env `ASSESS_UC_PAGES=true` (default `false`). It is **best-effort**:
   the app lists Pages via the Knowledge Pages API **as the service principal**, which needs the
   **same account-level `MANAGE DISCOVER`** grant as step 7 (the viewer's `sql`-scoped token can't
   call that API). When off, the app makes no Pages calls and the Domains score is unchanged. When
   on but the Pages API can't be read (no `MANAGE DISCOVER`, or Pages not enabled), Pages is reported
   as unavailable with an actionable message — it never lowers the Domains score. The deploy scripts
   do **not** auto-grant `MANAGE DISCOVER` (it's a UI-only curator permission).
9. Optional: to run the **live Genie-MCP answer-quality probe** (pillar 5), set the env
   `PROBE_GENIE_MCP=true` (default `false`). It is **diagnostic-only and never scored**: in the
   deferred enrichment phase the app asks a few of each standalone agent's **own** sample/benchmark
   questions against that agent's per-agent **managed MCP server**
   (`POST /api/2.0/mcp/genie/{space_id}`, the `query_space_*` tool), on-behalf-of the viewer with a
   service-principal fallback, and records **only** structure-derived booleans/counts/latency —
   answered, tool-level failure (`isError`), and transport/protocol **unavailable** (kept separate
   from a measured result). It never reads/stores/logs answer text or structured values, and does
   not guess SQL-generated/clarification. It needs the app's **`genie` user scope** (step 6), the
   workspace's Genie **Managed MCP preview** enabled, `CAN_RUN` on the agent, and `CAN_EDIT` for the
   questions to be readable. A 404/401/403/timeout → the agent is "not assessed / unavailable" and
   never lowers the score. When off, the app makes **no** MCP calls and behaves exactly as before.

```sql
GRANT USE CATALOG ON CATALOG system TO `<app-service-principal-id>`;
GRANT USE SCHEMA ON SCHEMA system.information_schema TO `<app-service-principal-id>`;
GRANT SELECT ON SCHEMA system.information_schema TO `<app-service-principal-id>`;
GRANT USE SCHEMA ON SCHEMA system.access TO `<app-service-principal-id>`;
GRANT SELECT ON SCHEMA system.access TO `<app-service-principal-id>`;
GRANT USE SCHEMA ON SCHEMA system.query TO `<app-service-principal-id>`;
GRANT SELECT ON SCHEMA system.query TO `<app-service-principal-id>`;
-- For each catalog you want assessed, run these three (replace <catalog>):
GRANT USE CATALOG ON CATALOG `<catalog>` TO `<app-service-principal-id>`;
GRANT USE SCHEMA ON CATALOG `<catalog>` TO `<app-service-principal-id>`;
GRANT SELECT ON CATALOG `<catalog>` TO `<app-service-principal-id>`;
```

The defaults work. The app lets users pick the catalogs to assess. To change the default catalogs,
the brand, or the Genie space at deploy time, use the [terminal or CI path](#advanced-terminal-or-ci).

### Upgrade to a new release

Resources, history, and the app itself are not touched. Only the code changes. No Postgres grant step is needed. The app creates its own history schema on a new database. If Lakebase history cannot start, the app still runs without history, and the status still shows **Running**.

1. Open the app. Click the arrow next to **Deploy**, then **Deploy using a different source**.
2. On the **From Git** tab, enter the new release tag, for example `v1.4.0`. Keep **Source code
   path** as `app`.
3. Click **Deploy**. Wait until the deployment finishes. Then check that the app status shows **Running**. A deployment can succeed while the app fails to start.

**Rollback.** Follow the same steps, and enter an older tag. Only releases that contain
`app/app.yaml` can be deployed from Git. For an older release, use the workspace source
(see *Migrate from an older install* below).

**Do not:**

- Delete the app. Upgrade it instead.
- Drop the Lakebase history database.
- Change the `lakebase-db` resource to another database, unless you want a new, empty history.

### Migrate from an older install

Use this if your app runs from a workspace folder: you installed it before deploy-from-Git was
supported, with the notebook installer (`notebooks/install.py`, now removed) or with
`bundle deploy` + `post_deploy.py`. You keep the same app, so you keep its history, its service
principal and its grants. The app overview shows a workspace folder, not a Git repo, as its source.

1. **Write down your settings.** Open the app's source folder. The app overview shows it as the
   source code path. Open `app.yml` in that folder, and note any value you changed from the
   default: `ASSESS_CATALOGS`, `BRAND_NAME`, `GENIE_SPACE_ID`, `FORCE_SP`, `GENIE_ALLOW_SP_FALLBACK`.
   A deploy from Git uses the defaults in the release's `app/app.yaml`. It does not copy these values.
2. **Check the resources.** On the app's configuration page, the app must have a `sql-warehouse`
   resource. If it uses history, it must also have a `lakebase-db` resource that points to the
   database named in `LAKEBASE_DATABASE` in that `app.yml`. Add a missing resource with
   **+ Add resource**, with the same key.
3. **Deploy from Git.** Do the steps in *Upgrade to a new release*. Enter the repo URL
   `https://github.com/databricks-solutions/genie-ontology-readiness.git` if the app asks for it,
   and use a release tag that contains `app/app.yaml`.
4. **Check.** The status shows **Running**, and your saved runs are in the history. The app finds
   its existing tables and keeps using them. You do not need to run the GRANT SQL again.
5. **Settings.** If step 1 showed values that you changed, and you need them, use the
   [terminal or CI path](#advanced-terminal-or-ci). Otherwise the defaults apply.

**Rollback.** Click the arrow next to **Deploy**, then **Deploy using a different source**. Select
the workspace source, and enter the old source folder from step 1. The old folder is not changed
by a deploy from Git.

### Advanced: terminal or CI

Use this path only if you already work with the Databricks CLI, or if a pipeline deploys the app,
for example to set the default catalogs, the brand, or the Genie space at deploy time. It needs
Node.js, the Databricks CLI, and Python 3.9+.

- It deploys from a workspace folder, not from Git. A later **Deploy from Git** in the Apps UI goes
  back to the release defaults.
- History works with both Lakebase kinds. **Autoscaling is the default**: with `USE_LAKEBASE=true`
  and no `LAKEBASE_INSTANCE_NAME`, the script idempotently creates-or-reuses the Autoscaling
  project / branch / endpoint / database and the app SP's Postgres role, attaches the `lakebase-db`
  resource itself (no manual `apps update`), and restarts the app. **Provisioned** is legacy: it
  runs only when you set `LAKEBASE_INSTANCE_NAME` to an existing instance.
- It keeps every setting you do not set, and it stops before any change if the deployed settings
  cannot be read, or if the run would turn history off, switch an Autoscaling app to a Provisioned
  instance, or point it at another database/branch. An app deployed from Git with no custom
  settings counts as having the release defaults.

```bash
# Stable: the latest release (recommended)
tag=$(gh release view --repo databricks-solutions/genie-ontology-readiness --json tagName -q .tagName)
git clone --branch "$tag" https://github.com/databricks-solutions/genie-ontology-readiness.git
```

First install, from the repo root:

```bash
# 1. Build the frontend
cd app/frontend && npm install && npm run build && cd ../..

# 2. Create the app and its SQL warehouse resource
databricks bundle deploy -t prod --profile <p> --var="warehouse_id=<id>"

# 3. Grant the app read access, set up history, and deploy the app
export DATABRICKS_PROFILE=<p>
export TARGET=prod
export WAREHOUSE_ID=<id>
export USE_LAKEBASE=true                        # optional: per-user history (Autoscaling, the default)
# Provisioned (legacy) only: set an existing instance instead of taking the Autoscaling path.
#   export LAKEBASE_INSTANCE_NAME=<instance>
#   export LAKEBASE_DATABASE=ontology_readiness
# Reuse an existing Autoscaling endpoint instead of deriving one from the app name:
#   export LAKEBASE_ENDPOINT_NAME=projects/<p>/branches/<b>/endpoints/<e>
python3 scripts/post_deploy.py
```

With `USE_LAKEBASE=true` and no `LAKEBASE_INSTANCE_NAME`, the script takes the **Autoscaling** path
(the default): it creates-or-reuses the project / branch / endpoint / database and the app SP's
Postgres role, resolves the database's real (underscore) Postgres name, attaches the `lakebase-db`
resource, and restarts the app. Run the upgrade command below once more after the first install:
the app's service principal id — needed for its Postgres role — is known only after step 2 creates
the app.

Upgrade, from the repo root, after you check out the new tag:

```bash
# 1. Get the new release
git fetch --tags origin
git checkout "$(gh release view --repo databricks-solutions/genie-ontology-readiness --json tagName -q .tagName)"

# 2. Build the frontend
cd app/frontend && npm install && npm run build && cd ../..

# 3. Upgrade the app in place
DATABRICKS_PROFILE=<p> TARGET=prod python3 scripts/post_deploy.py
```

- **Change one setting:** set only that variable. An empty value clears it, for example `ASSESS_CATALOGS=`.
- **Start fresh:** `RESET_SETTINGS=true`. Each setting you do not set uses the release default. It
  does **not** detach or repoint an attached Autoscaling history database — that stays put; to move
  history on purpose, detach the `lakebase-db` resource in the Apps UI first.
- **Infrastructure change** (the release notes say `databricks.yml` changed): `INFRA=true`. This runs
  `bundle deploy`. It needs the bundle state of the first install. If you are not the user who ran
  it, bind the app first with `databricks bundle deployment bind ontology_readiness <app-name> -t prod`.

The `-t <target>` selects the environment and fixes the app name (`dev` → `genie-ontology-readiness-dev`,
`stg` → `…-stg`, `prod` → the bare `genie-ontology-readiness`). There is no `--var app_name`. Never run
`bundle destroy`, and never drop the history database.

### Contributor previews (sanctioned isolated path)

Use `scripts/preview.sh` to test your PR branch in **any workspace you target**. This is the
sanctioned exception to the “never deploy by hand” rule for the shared dev/stg/prod apps and to the
no-destroy rule for their history. A preview is a **full Databricks Apps deploy of `gor-pr-<slug>`
straight from a Git ref** (your PR branch, source path `app`): the Databricks Apps platform builds
the frontend **server-side** on deploy — exactly like the standard Git-based Apps deploy above — so
you need **no local Node/npm, no local `app/frontend/dist`, and no Python dependencies**. Previews
are per-slug isolated (the app name `gor-pr-<slug>` cannot affect dev/stg/prod). **Per-PR Lakebase
history is on by default**: a single dedicated, long-lived Lakebase Autoscaling project
(`--lakebase-project` / `PREVIEW_LAKEBASE_PROJECT`, default `gor-previews`) is created-or-reused,
and each preview gets its own cheap copy-on-write **branch** off it (`gor-pr-<slug>`) with its own
database — so a preview exercises the app's per-user assessment/plan history. Pass `--no-lakebase`
(or `PREVIEW_LAKEBASE=off`) for a pure-stateless **deploy** (only the dedicated SQL warehouse
resource, no `lakebase-db`; any already-attached `lakebase-db` is detached). Lakebase provisioning
is best-effort and **failure-isolated**: if anything fails (provision, attach, or role) the git
deploy still runs and the app still reaches RUNNING — just stateless, with no `lakebase-db` left
attached.

**Each preview provisions its own dedicated SQL warehouse** named `gor-pr-<slug>` (the same name
as the app) rather than borrowing a shared one — so a preview is never throttled by, or in
contention with, another project's warehouse. On deploy it is **created-or-reused** by exact name
(never duplicated): serverless `PRO`, a single small cluster (`--warehouse-size` /
`PREVIEW_WAREHOUSE_SIZE`, default `Small`) with a short idle auto-stop (`--warehouse-auto-stop-mins`
/ `PREVIEW_WAREHOUSE_AUTO_STOP_MINS`, default `10` minutes); its id is attached as the
`sql-warehouse` resource. The managed warehouse also carries a durable **ownership tag**
(`tags.custom_tags` `{gor_preview_managed: gor-pr-<slug>}`) — the authoritative proof the tool
created it, used to guard teardown (below). Unlike Lakebase, a warehouse is **required** — if
managed creation fails and you did not bring your own, the deploy **fails** (before the app is
created) with an actionable error; the create-or-reuse read also **fails closed** on an unreadable
warehouse inventory rather than risk creating a duplicate. To **bring your own** existing warehouse
instead, set `WAREHOUSE_ID=<existing warehouse id>`; the tool then never creates or deletes it (the
bring-your-own path sets no ownership tag, so your warehouse is never reaped — even if its name
happens to collide with `gor-pr-<slug>`). Destroy reaps the dedicated warehouse (see below).

You need permission to deploy Databricks Apps, to **create SQL warehouses** (unless you bring your
own via `WAREHOUSE_ID`), and — for history — to create Lakebase projects/branches; plus CLI
authentication and the branch pushed to the repo (Databricks clones it to build). Resolving the
branch from `--pr` needs the GitHub CLI (`gh`) installed and authenticated; otherwise pass
`--branch <git-branch>` (and `--git-url` for a fork):

```bash
# A dedicated gor-pr-<slug> warehouse is created automatically (needs create-warehouse permission):
bash scripts/preview.sh deploy --profile <your-profile> --pr 159
# …or bring your own existing warehouse (then never created or deleted by the tool):
WAREHOUSE_ID=<your-warehouse-id> bash scripts/preview.sh deploy --profile <your-profile> --pr 159
# Tear down (same workspace + deploying identity) — also deletes the dedicated gor-pr-<slug> warehouse:
bash scripts/preview.sh destroy --profile <your-profile> --pr 159 --yes
```

Deploy points `gor-pr-<slug>` at the Git ref, triggers a server-side build, grants the all-users
group `CAN_USE` (shareable org-wide), and prints the app URL. The **Git branch** defaults to the
PR head for `--pr` (resolved via `gh`), otherwise the current checked-out branch; override it with
`--branch <git-branch>`. The **slug** (app name) comes from `--pr` (preferred), `--slug`, or a
sanitized current branch; it must be `[a-z0-9-]`, start/end with a letter or digit, and fit 23
characters. The repo URL for `--pr` is the PR's **head repository** (so a PR from a fork deploys
from the fork); otherwise it defaults to your `origin` remote. `--git-url` / `--git-provider`
override. If `gor-pr-<slug>` already exists, the deploy reconciles it: it redeploys the requested
branch when the repo/provider/warehouse match, and otherwise stops with an actionable message
(e.g. a legacy bundle-created preview with no Git source — destroy and redeploy). Destroy deletes
the app, **always reaps the per-PR Lakebase branch + its database** (discovered from the app's
`lakebase-db` resource, else derived from the slug) — but **never the shared project**, which other
previews branch off — **and reaps the dedicated `gor-pr-<slug>` SQL warehouse** (discovered from the
app's `sql-warehouse` resource, else by name) — but **only a warehouse carrying the
`gor_preview_managed` ownership tag**, so a shared or bring-your-own warehouse is **never** deleted
even if its name collides with `gor-pr-<slug>`. `--no-lakebase` is a **deploy-only** concept:
destroy reaps the branch and the warehouse regardless, so neither leaks (the sweeper and manual
teardown both rely on this). Both reaps are idempotent (tolerate an already-gone app, branch or
warehouse); the branch reap is guarded to a `gor-pr-<slug>` branch, and the warehouse reap deletes
only when the warehouse's name is exactly `gor-pr-<slug>` **and** it carries the ownership tag (the
tag, not the name, is the authoritative ownership check). Destroy prompts for confirmation unless
`--yes` (alias `--auto-approve`) is passed (required for unattended/agent teardown).

`--profile` overrides `DATABRICKS_PROFILE`; if both are absent, normal CLI default auth applies,
including `DATABRICKS_HOST` with credentials. No workspace or profile is built in. Optional env:
`GIT_CREDENTIAL_ID` (a Databricks Git-credential id, if the repo needs auth to clone — a public
repo usually does not); `SHARE_GROUP` (the all-users group to grant, default `account users`; set
empty to skip sharing); `PREVIEW_LAKEBASE_PROJECT` (dedicated Lakebase project, default
`gor-previews`); `PREVIEW_LAKEBASE=off` (stateless); `WAREHOUSE_ID` (bring your own warehouse
instead of the dedicated one — never created or deleted); `PREVIEW_WAREHOUSE_SIZE` (dedicated-
warehouse size, default `Small`); `PREVIEW_WAREHOUSE_AUTO_STOP_MINS` (dedicated-warehouse idle
auto-stop minutes, default `10`). The preview uses the **committed** `app.yaml`:
this script renders nothing into it. History turns on purely from the attached `lakebase-db`
resource plus the committed `USE_LAKEBASE: auto` + `LAKEBASE_HOST valueFrom: lakebase-db` (the
running app resolves the endpoint, the underscore Postgres database name, and the user from the
resource itself); `ASSESS_CATALOGS` / `GENIE_SPACE_ID` take their committed defaults — commit
changes on your branch to customize. Automatic catalog/system grants are skipped for previews, so
restricted data is reported as unavailable; an admin can apply the app's `/api/setup/grants` SQL
separately if needed. Always run `destroy` when finished. See `bash scripts/preview.sh --help` for
inputs.

### Run the assessment without the app (Genie Code skill)

If your workspace can't install Databricks Apps (security review, deployment, or
service-principal constraints), use the standalone skill in
[`skills/genie-ontology-readiness/`](skills/genie-ontology-readiness/) instead. The
Genie Code agent runs the same read-only `information_schema` and system-table SQL as
the app, using **your own** Unity Catalog permissions. It produces the same seven-pillar
scorecard, maturity level, readiness stage, and prioritized gaps, with no app, app
service principal, or Lakebase.

There are two ways to install it. **Start with the workspace folder:** it needs no
preview. Publish it as a Unity Catalog skill only if you need UC grants, tags and
audit for sharing, and your workspace can turn on the Beta previews it needs. A UC
skill loads in **Genie One** only: Genie Code reads skills from workspace folders, not
from Unity Catalog.

#### 1. Install it in a workspace skills folder (recommended, no preview needed)

Genie Code loads every skill in `/Workspace/.assistant/skills/` (all users) and
`/Users/<you>/.assistant/skills/` (just you)
([docs](https://docs.databricks.com/aws/en/genie-code/skills)). Genie One's
*Customizations → Skills* lists the same folders. From the repository root:

```bash
P=<your-profile>
# Everyone in the workspace:
databricks workspace import-dir skills/genie-ontology-readiness \
  /Workspace/.assistant/skills/genie-ontology-readiness --overwrite -p $P
# ...or only you:
# databricks workspace import-dir skills/genie-ontology-readiness \
#   "/Users/<you>/.assistant/skills/genie-ontology-readiness" --overwrite -p $P
```

To update it, run the same command with the new release. Access follows the folder's
workspace permissions.

#### 2. Optional: publish it as a Unity Catalog skill (Beta, Genie One only)

A [UC skill](https://docs.databricks.com/aws/en/ai-gateway/govern-skills) is a securable
(`<catalog>.<schema>.genie-ontology-readiness`), so access is managed with grants, tags
and audit like any other UC object. **This path is Beta** and needs two previews
([docs](https://docs.databricks.com/aws/en/genie-one/chat#share-a-skill-with-your-team)):

- **Enhanced Unity AI Gateway**: account console → *Previews* (account admin).
- **Unity Gateway skills in Genie**: workspace → *Previews* (workspace admin,
  [how](https://docs.databricks.com/aws/en/admin/workspace-settings/manage-previews)).

Genie Code doesn't load UC skills
([Genie Code skills docs](https://docs.databricks.com/aws/en/genie-code/skills) cover
workspace folders only), so keep the step 1 install for Genie Code users.

Use a schema in a standard (not foreign) catalog with managed storage. Publishing needs
`USE CATALOG`, `USE SCHEMA` and `CREATE VOLUME`; updating needs `WRITE VOLUME` and
`READ VOLUME`; people who run the skill need `USE CATALOG`, `USE SCHEMA` and
`READ VOLUME`. From the repository root:

```bash
P=<your-profile>; CAT=<catalog>; SCH=<schema>; NAME=genie-ontology-readiness
HOST=$(databricks auth describe -p $P -o json | jq -r .details.host)
TOKEN=$(databricks auth token -p $P | jq -r .access_token)

# a. Create the skill securable (first publish only)
databricks api post "/api/2.1/unity-catalog/skills?parent=schemas/$CAT.$SCH&skill_id=$NAME" \
  --json '{}' -p $P

# b. Upload the bundle (raw bytes, one PUT per file)
for f in SKILL.md references/pillar-signals.md references/scoring-and-output.md; do
  curl -sf -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
    --data-binary @skills/$NAME/$f "$HOST/api/2.0/fs/files/Skills/$CAT/$SCH/$NAME/$f?overwrite=true"
done

# c. Finalize: the server validates SKILL.md's frontmatter and serves the new bundle
databricks api post "/api/2.1/unity-catalog/skills/$CAT.$SCH.$NAME/finalize" -p $P
```

To **update** a published skill, rerun steps b and c; grants, tags and the owner are
kept. The upload overwrites and adds files but never deletes them, so if a release
removes a file, delete it from `/Skills/$CAT/$SCH/$NAME/` as well.

> `databricks fs cp <dir> dbfs:/Skills/...` also uploads the bundle, but it fails with
> *"Public DBFS root is disabled"* on workspaces that disable the DBFS root. The Files
> API `PUT` above works either way.

You can also publish from the UI instead: install the skill in your workspace folder
(step 1), then in Genie One open *Customizations → Skills*, select the skill, click
**Share**, and pick a catalog and schema under **Publish to**.

**Share it.** Sharing is a UC grant, not a copy: users read the live skill under your
grants and audit. Grant the people who run it:

```sql
GRANT USE CATALOG ON CATALOG <catalog> TO `<group>`;
GRANT USE SCHEMA, READ VOLUME ON SCHEMA <catalog>.<schema> TO `<group>`;
```

Or, in Genie One, open *Customizations → Skills*, select the skill, click **Share**, add
users or groups, and click **Done**. Only the skill's owner, or a principal with
`MANAGE` on it, can change its grants.

**Enable or install it.** In Genie One, *Customizations → Skills* lists shared skills
next to your own (or use **+** → *Skills* → *Browse skills* in a chat). A skill you
published yourself shows an **Enable skill** switch, off by default; turn it on. A
skill a teammate shared with you shows **Install**. Enabled and installed skills also
run in Genie One scheduled tasks. The Genie One UI can't add files to a published skill, so update it
with steps b and c above (or Catalog Explorer).

**Use it from a local coding agent (optional).** The
[Unity Gateway CLI](https://docs.databricks.com/aws/en/agents/uc-skills/use-uc-skills)
downloads the published skill into Claude Code, Codex, Gemini, OpenCode, or Copilot:

```bash
uv tool install git+https://github.com/databricks/unity-gateway
ug configure --agents claude --workspaces https://<workspace-host>
ug skills add --names <catalog>.<schema>.genie-ontology-readiness
```

A download is a point-in-time copy; run `ug skills add` again after each release.

More: [create and share UC skills](https://docs.databricks.com/aws/en/agents/uc-skills/create-share-uc-skills)
· [Skills API reference](https://docs.databricks.com/aws/en/ai-gateway/skill-reference).

After installing or updating by either path, **start a new chat**; chats already open
keep the old version.

#### 3. Run it

1. In Genie Code or Genie One, ask *"Assess this workspace's Genie Ontology
   readiness"* (or type `/genie-ontology-readiness`).
2. You need `USE CATALOG` + `SELECT` on the catalogs to assess. `SELECT` on
   `system.information_schema`, `system.access.audit`, `system.query.history`, and
   `system.access.table_lineage` makes the result richer. A pillar whose reads are
   denied is reported as *unavailable*; it doesn't fail the run.

#### Keeping the skill in sync with the app

The skill and the app share one signal spec: weights, levels, stages, the roll-up
rules, and each migrated pillar's SQL, score formula, and gap text live in
`app/server/pillars.py` and `app/server/signal_spec.py`. The matching sections of the
skill's docs are generated from them. To change a signal, edit the spec, run
`python3 scripts/render_skill.py`, and commit both. `scripts/check.sh` fails if the
skill docs are stale. Pillars not yet migrated to `signal_spec.py` are still
transcribed by hand and must be updated in both places
([#108](https://github.com/databricks-solutions/genie-ontology-readiness/issues/108)).

## Programmatic assessment API

The assessment can be configured, run, and scored over HTTP with **no UI and no SSE
parsing** — for preview/CI smoke tests that assert on scores, scheduled runs, and
agent-facing tooling (the follow-up MCP interface, #191, builds on this). Scores are a
deterministic function of the technical findings for a fixed **scope + identity**, so
assertions are stable. All endpoints are under `/api` and reuse the exact scoring,
scope-hashing, run, and identity machinery the UI uses — there is no parallel path and
no behavior change to the UI flow.

### Full assessment

| Method & path | Purpose |
|---|---|
| `POST /api/assess/runs` | Start a background run; returns `{"run_id": ...}`. Body (all optional): `catalogs`, `schemas`, `workspace_filter` (`{mode, workspace_ids}`), and the per-call behavior flags below. `?wait=<seconds>` (bounded by `GOR_MAX_RUN_SECONDS`) blocks and returns the **scorecard inline** when the run finishes within the wait (a one-call "run + wait"); otherwise it returns the status with HTTP 202. One run per identity at a time (a second → 409 with the active `run_id`). |
| `GET /api/assess/runs/{id}` | Status JSON: `{run_id, state, elapsed_s, error, scope, scope_hash}`, where `state` ∈ `running`/`finished`/`cancelled`/`error`. No SSE. |
| `GET /api/assess/runs/{id}/result` | The final scorecard held on the run — `{run_id, overall, pillars, top_gaps, scope, scope_hash}` (plus `snapshot_id`/`snapshot_saved` when history is on). `?wait=<seconds>` long-polls (bounded by the run cap) for a still-running assessment. Stays readable for the run's retained lifetime (~15 min) **regardless of whether Lakebase history is on**. Returns HTTP 202 with the status while the run is still working. |
| `GET /api/assess/runs/{id}/events?after=n` | The existing reconnectable SSE progress stream (unchanged). |
| `DELETE /api/assess/runs/{id}` | Stop a running assessment (unchanged). |

A typical headless flow: `POST /api/assess/runs` with your scope → poll
`GET …/result?wait=240` until it returns 200 → assert on `overall.score` and the
per-pillar `score` / `level`. (Or just `POST /api/assess/runs?wait=240` for a single
blocking call on a scope small enough to finish inside the wait.)

### Single pillar

`POST /api/assess/pillars/{pillar_key}` runs **one** pillar's probe in isolation and
returns `{key, score, level, available, signals, gaps, metrics, identity,
source_queries, …}` — the fast path for iterating on a single probe without paying for
a full 7-pillar run. The body takes the same `catalogs` / `schemas` /
`workspace_filter` scope and behavior flags as a run. Valid `pillar_key` values:
`uc_foundation`, `metadata`, `relationships`, `metrics`, `genie_agents`, `domains`,
`adoption`; any other key → **400**. A pillar whose data the caller can't read degrades
gracefully to `available: false` (never an error). A single pillar is **not**
renormalized to an overall score — you get that pillar's 0–4 score as it would appear
inside a full assessment for the same scope + identity.

### Per-call behavior flags

`force_sp`, `assess_uc_pages`, and `probe_genie_mcp` are deploy-time defaults (env in
`app.yaml`). Any of them may be overridden **per request** on the run or single-pillar
body; the effective value is the request override when present, else the deployed
default (`effective = request → deployed default`). `force_sp: true` forces SP-only
reads for that call under the **unchanged** OBO-first / SP-fallback identity policy — it
grants no privilege the SP fallback could not already reach and adds no side channel
that bypasses it.

(The deployed `GENIE_SPACE_ID` is **not** a per-request override: it drives only the
live Genie *conversation* answer-quality demo, whereas the Genie pillar derives the
agents it assesses from `system.access.audit` — so a per-request `genie_space_id` would
not change which agent the assessment tests.)

### Identity / auth for external callers

The API runs under the **same identity policy as the UI** (OBO-first, SP fallback; see
**Permissions required** below). A caller carries identity with the
`X-Forwarded-Access-Token` header (OBO reads + token-verified ownership) and
`X-Forwarded-Email` (ownership fallback). In Databricks Apps the platform proxy injects
these and strips inbound copies, so a browser user is attributed automatically.

An **external caller that is not behind the Apps proxy** is governed by **which headers
it supplies** — the API still honors what it is given:

- **A valid `X-Forwarded-Access-Token`** → reads run **OBO** as that token's identity
  (SP fallback as usual), and the run is attributed to the **workspace-verified**
  identity for that token (`resolve_principal`).
- **`X-Forwarded-Email` only** (no token) → there is no OBO identity, so reads are
  **service-principal**, but the run is attributed to that **email**, not the shared
  bucket.
- **No forwarded identity headers at all, in a deployed app** → **service-principal
  reads** that share the `unattributed` history bucket (runs are not attributed to a
  specific user), and a warning is logged.
- **Local execution** (not running inside Databricks Apps — e.g. `python app.py`) →
  reads use the local SP/CLI identity and history is attributed to `LOCAL_PRINCIPAL`
  (`security.py`).

The API adds no way to bypass this — it cannot read as a user whose token it does not
carry.

### MCP (agent-facing) interface

The same assessment verbs are exposed as a minimal **Model Context Protocol (MCP)**
JSON-RPC 2.0 server (#191), served from the app at **`POST /api/mcp`** — so an agent can
discover and drive the assessment with no bespoke client. It is a thin wrapper over the
programmatic API above: the tools call the **same in-process handlers**, so there is no
duplicated scoring logic, no second code path, and no new runtime dependency (it reuses
the JSON-RPC conventions the app already speaks for its Genie-MCP probe).

Methods: `initialize`, `tools/list`, `tools/call` (plus `ping` and `notifications/*`).
One JSON-RPC message per POST, answered as `application/json`; a notification (no `id`)
is acknowledged with HTTP 202 and no body. Tools:

| Tool | Wraps | Purpose |
|---|---|---|
| `configure_and_run_assessment` | `POST /assess/runs` | Start a background run → `{run_id}`. |
| `run_assessment_and_wait` | `POST /assess/runs?wait=` | Start + block up to `wait` s for the scorecard (one call). |
| `run_pillar` | `POST /assess/pillars/{key}` | Run one pillar in isolation (`pillar_key` validated against the canonical keys). |
| `get_run_status` | `GET /assess/runs/{id}` | Run status JSON. |
| `get_run_result` | `GET /assess/runs/{id}/result` | Final scorecard (optional `wait` long-poll). |
| `cancel_run` | `DELETE /assess/runs/{id}` | Stop a running assessment. |
| `list_snapshots` | `GET /assess/history` | The caller's saved history. |
| `get_snapshot` | `GET /assess/snapshot/{id}` | One saved assessment. |
| `compare_snapshots` | `GET /assess/compare` | Per-pillar + overall deltas between two saved runs. |

Tool arguments mirror the REST body exactly: scope (`workspace_filter {mode,
workspace_ids}`, `catalogs`, `schemas`) and the per-call behavior flags (`force_sp`,
`assess_uc_pages`, `probe_genie_mcp`). Each tool carries a self-describing JSON input
schema so capability is discoverable via `tools/list` with no external docs. (As with the
REST body, the deployed `GENIE_SPACE_ID` is **not** a per-call argument — it drives only
the live Genie conversation demo, not which agent the Genie pillar assesses.)

**Identity — no privilege escalation.** The JSON-RPC request rides the same FastAPI
transport as the REST API, so the Apps proxy's `X-Forwarded-Email` /
`X-Forwarded-Access-Token` headers are present on it. The endpoint resolves ownership with
the **same `current_principal`** dependency the REST routes use and forwards the same OBO
token into the handlers, so every tool runs under exactly the app's identity policy
(OBO-first, SP fallback) and **never with more access** — per-user reads are scoped to the
resolved principal, so one caller cannot reach another's runs or history by guessing an id,
and no new secret material is introduced.

## Permissions required

The app reads only **metadata** (`information_schema`, tags) and **system tables**
(`system.access.*`, `system.query.*`) — never your actual table data. Every signal
defaults to **on-behalf-of-user (OBO)** with an automatic **SP fallback**:

- **Interactive** — a person viewing the app. With **on-behalf-of-user (OBO)**
  authorization enabled, **every signal runs as the viewing user** (their own Unity
  Catalog + system-table grants), so the assessment reflects exactly what *you* can
  see. If a given read fails because you lack a grant the app SP holds (system
  tables are the common case), that read **falls back to the app SP** rather than
  dropping the signal.
- **Unattended** — a run with no user token: the app got no signed-in user, or OBO
  is off (also local dev). Every read then runs as the app **service principal (SP)**,
  so the SP must hold the grants below. A run that you start and then leave (close the
  tab) is not unattended: it keeps your identity until it finishes.

A few reads are **always** the SP (they can't run OBO): the Genie REST API (not
covered by the `sql` user scope) and Lakebase credential minting. The Domains REST API
is tried as the viewer first, but the `sql`-scoped token is refused, so in practice it
also runs as the SP. The opt-in **live Genie-MCP answer-quality probe**
(`PROBE_GENIE_MCP`, off by default; diagnostic-only, never scored) is the exception that
*does* run OBO against the Genie API: the app carries the `genie` user scope for it, so it
probes each agent on-behalf-of the viewer first and falls back to the SP — see the Genie
live-MCP row below and the deploy notes.

> [!NOTE]
> **Lakebase history: the SP Postgres role and the database-name trap.** For history, the app
> connects to Lakebase as its own service principal, so the SP needs a **Postgres role** on the
> Lakebase branch. On the **Autoscaling** (default) path, `post_deploy.py` creates it for you: a
> role whose id starts with a letter (`gor-<sp>`, the SP client-id UUID sanitized) and whose
> `postgres_role` is the raw SP client-id UUID, then it grants that role schema privileges on the
> history schemas. **Database-name trap:** a Lakebase Autoscaling database has a hyphenated
> *resource id* (e.g. `databricks-postgres`) that is **not** its actual Postgres database name,
> which is the underscore form (e.g. `databricks_postgres`, read from
> `databricks postgres get-database <resource> -o json` → `.status.postgres_database`). The app
> must connect using the underscore name — the hyphenated id fails pool init with
> `database "databricks-postgres" does not exist`. `post_deploy.py` resolves and renders the
> underscore name into `LAKEBASE_DATABASE`; a Git deploy's runtime resolves it the same way.

### Who needs what

| Assessment area | Reads from | Grant needed (held by the **viewer** under OBO, or by the **SP** when unattended) |
|---|---|---|
| Run any query | SQL warehouse | `CAN USE` on the warehouse |
| UC Foundation · Metadata · Relationships · Metrics · Domains (tags) | catalog / `system.information_schema` | `BROWSE` on each assessed catalog (metadata-only, least privilege) — or `USE CATALOG`+`USE SCHEMA`+`SELECT` |
| "Not in Unity Catalog" coverage | `hive_metastore.information_schema` | read on `hive_metastore` (if legacy access is enabled) |
| Domains (Discover domains and subdomains; needed to score this pillar) | Domains REST API (Beta) | `MANAGE DISCOVER` on the **SP**, granted by an **account admin**: Discover → ⋮ → **Manage Domains** → **Permissions** → **Grant Permissions**. Account and workspace admins hold it by default; the docs name account admins as the ones who grant it. The viewer's `sql`-scoped token can't call this API, so the app retries as the SP. Without it, the Domains pillar is **not scored**: it's left out of the overall score, and domains aren't guessed from tags |
| UC Pages (opt-in Domains signal — `ASSESS_UC_PAGES=true`; off by default) | Knowledge Pages REST API (Beta) | The **same account-level `MANAGE DISCOVER`** on the **SP** as Domains. Pages are listed **as the SP** (the viewer's `sql`-scoped token can't call the knowledge API). Without it (or with Pages not enabled) Pages is reported **unavailable** with an actionable message — it never lowers the Domains score. Not auto-granted by the deploy scripts |
| Genie Agents (count + activity) | `system.access.audit` (`aibiGenie` events) | `USE`+`SELECT` on `system.access` |
| Genie live MCP answer-quality probe (opt-in — `PROBE_GENIE_MCP=true`; off by default; **diagnostic only, never scored**) | each agent's per-agent managed MCP server (`POST /api/2.0/mcp/genie/{space_id}`) | The app's `genie` user scope (`databricks.yml`; added on app **create** — on an existing app run `databricks apps update <name> --json '{... "user_api_scopes":["sql","genie"] ...}'`), the workspace's Genie **Managed MCP preview** enabled, `CAN_RUN` on the agent to probe it, and `CAN_EDIT` for its sample/benchmark questions to be readable. Probed **on-behalf-of the viewer first, SP fallback** via the `query_space_*` tool; a 404/401/403/timeout (or any transport/protocol failure) → that agent is "not assessed / unavailable" (distinct from a measured answer), and never lowers the score. Only structure-derived booleans/counts/latency are recorded (answered, tool-level failure, unavailable) — never answer text, structured values, or row data |
| Adoption & Activity | `system.access.audit`, `system.query.history` | `USE`+`SELECT` on `system.access` and `system.query` |
| Top‑10 most‑accessed + certified | `system.access.table_lineage` + `information_schema.table_tags` | `USE`+`SELECT` on `system.access` + catalog metadata |
| Plan / Assistant (LLM) | Foundation Model API | model serving / FMAPI enabled for the workspace |

> [!NOTE]
> **SP fallback.** Under OBO each signal is attempted **as the viewer first**. If
> that read fails — most commonly because the viewer lacks a grant the app SP holds
> (system tables such as `system.access` / `system.query`) — the app **transparently
> retries the same read as the service principal** instead of dropping the signal.
> This means a signal can appear in the assessment even when the viewer can't read
> it directly, *provided the SP is granted*. If neither the viewer nor the SP holds
> the grant, the signal degrades to "not available." The fallback is per-read and
> lives in `app/server/sql_client.py` (`execute_sql`); the SP-only reads that never
> attempt OBO (Genie REST, Lakebase) are opted out with `force_sp=True`.
>
> **SP-only mode.** To disable OBO entirely at deploy time, set the `FORCE_SP=true`
> env (in `app.yaml`, or `export FORCE_SP=true` before `post_deploy.py`). Every read
> then runs as the app SP regardless of any forwarded viewer token — useful when you
> want consistent, workspace-wide system-table signals (e.g. Adoption) that don't
> vary by who's viewing. The SP must hold the grants below. Default is `false`.

> [!NOTE]
> **Binding-aware catalog scoping.** When you narrow to specific workspaces, the app
> *tries* to scope the metadata pillars to the catalogs *bound* to those workspaces
> (READ / READ_WRITE bindings, plus OPEN catalogs) and to show an access badge per
> catalog. This resolution calls the Unity Catalog catalog/bindings REST APIs using
> **whatever identity the app already has** — the forwarded viewer (OBO) token when one
> is present, otherwise the app service principal — with **no SP fallback** for this
> read (unlike the SQL signals above, there is no OBO→SP retry here). So it only works
> when **that identity is itself authorized to read the UC catalog/bindings APIs**, and
> neither path below is a guaranteed switch:
>
> - **Via OBO** — only if the app carries a user scope that authorizes UC
>   catalog/bindings reads **and** the viewer holds metastore/catalog read. The app
>   presently declares only the `sql` user scope (see `databricks.yml`), which does
>   **not** authorize these UC REST calls, so a forwarded viewer token generally can't
>   read them today.
> - **Via the service principal** — grant the app SP metastore read on catalogs/bindings.
>   This takes effect only when the **SP identity is actually used**: no viewer token is
>   forwarded, or `FORCE_SP=true`. If an under-privileged viewer token *is* forwarded,
>   the resolution still runs as that viewer and can fail even though the SP is granted.
>
> When the **top-level catalogs list** can't be read with the current identity, the app
> **falls back to a SQL-enumerated catalog list** (`available: false`): the picker still
> works as a manual scope control, with no access badges and no automatic
> workspace→catalog scoping, and the UI shows a note saying so. That SQL fallback needs
> only catalog-level `SELECT`, so the assessment itself is unaffected.
>
> **Known limitation:** the `available: false` SQL fallback and its notice cover only a
> failure to read the **catalogs list**. If the catalogs list reads fine but an
> individual catalog's **bindings** read fails, that failure is swallowed (treated as no
> bindings), so the affected *isolated* catalog is **silently omitted** from the scoped
> list while `available` stays `true` — there is no SQL fallback and no notice for that
> case. See **[CLAUDE.md](./CLAUDE.md)** for the resolution path (`app/server/bindings.py`).

`scripts/setup_app_permissions.py` (run by `post_deploy.py`) applies the SP grants; see
**[CLAUDE.md](./CLAUDE.md)** for the exact statements and the OBO details.

## Stack

FastAPI + React/Vite + Tailwind, deployed as a Databricks App via Databricks
Asset Bundles.

## License

Provided under the **Databricks License** — see [`LICENSE.md`](./LICENSE.md) and
[`NOTICE.md`](./NOTICE.md). Third-party dependencies are subject to their own licenses,
declared in the respective package manifests.

## Support

This project is a Databricks **Field Engineering solutions example**, published as a
demonstration accelerator. It is **not** an official Databricks product and is **not**
covered by any Databricks Support agreement, SLA, or warranty.

- **Provided AS-IS**, with no warranties or conditions of any kind. There are **no SLAs**
  and no commitment to maintenance, bug fixes, or future updates.
- **Community / field-maintained** on a best-effort basis by the owner below — not
  staffed by Databricks Support or Engineering.
- **Not a substitute for official guidance.** Validate GA / preview status against the
  official [Databricks documentation](https://docs.databricks.com/) before making
  decisions.
- To report a security issue, see [`SECURITY.md`](./SECURITY.md).

For questions or issues, **open an issue on this repository** or contact the maintainer:
**Allan Cao** (`allan.cao@databricks.com`). See [`NOTICE.md`](./NOTICE.md) for the full
disclaimer.

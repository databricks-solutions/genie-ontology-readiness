"""Lakebase (PostgreSQL-compatible) async client using asyncpg."""

import os
import time
import logging
import socket
import ssl
import threading
import uuid
import asyncio
from contextlib import asynccontextmanager, contextmanager
from typing import Optional

from server.history_schema import LEGACY_SCHEMA

logger = logging.getLogger(__name__)

# Will be set during app lifespan
_pool = None

# How long a single credential mint may take (TCP, TLS, auth) before it surfaces as
# the timeout error below. Preserves the 10 s total budget the hand-rolled aiohttp
# POST used; it bounds the mint call only, not the client construction.
_CREDENTIAL_TIMEOUT_SECONDS = 10

# The Databricks SDK transport logs full HTTP response bodies at DEBUG on this
# logger (databricks/sdk/_base_client.py::_record_request_log), and its redactor
# (databricks/sdk/logger/round_trip_logger.py::_mask) masks only a fixed set of
# field names — NOT the credential-response ``token`` field — so a mint response
# would write a LIVE Lakebase credential to the app log whenever this logger is at
# DEBUG (CWE-532). The old raw-aiohttp path never logged the body. The body log is
# gated solely by ``logger.isEnabledFor(DEBUG)`` and no Config knob disables it, so
# the mint runs under _suppress_sdk_body_logging to keep the token out of the log.
_SDK_LOGGER_NAME = "databricks.sdk"

# Reference-counted suppression state, guarded by a lock because credential mints
# CAN overlap (multiple users, concurrent credential refreshes) and each runs the
# guard in its own worker thread. The lock serializes the enter/exit bookkeeping so
# the ``databricks.sdk`` level is lifted exactly once (on the first active mint) and
# restored exactly once to its ORIGINAL value (after the last concurrent mint
# exits) — never lifted mid-overlap, never left permanently changed. Without the
# refcount, one mint restoring on exit would un-suppress the logger while another
# mint is still in flight (leaking its token) and could strand the level at INFO.
_sdk_log_lock = threading.Lock()
_sdk_log_state = {"count": 0, "saved_level": logging.NOTSET}


@contextmanager
def _suppress_sdk_body_logging():
    """Keep the ``databricks.sdk`` logger above DEBUG while ANY credential mint is
    active, so the SDK transport cannot DEBUG-log the (unredacted) credential
    response body — concurrency-safe across overlapping mints.

    Reference-counted under ``_sdk_log_lock``: the first concurrent entrant records
    the current level and (only if DEBUG is effective) raises it to INFO; the last
    to exit restores that saved level. The restore in ``finally`` runs even on
    exception. Higher-severity SDK logging keeps flowing and the logger is never
    muted globally or left modified past the final mint. Applied inside the
    worker-thread mint (not on the event loop) so that even a mint whose
    ``asyncio.wait_for`` times out and orphans its worker thread still suppresses a
    late response-body log."""
    sdk_logger = logging.getLogger(_SDK_LOGGER_NAME)
    with _sdk_log_lock:
        if _sdk_log_state["count"] == 0:
            _sdk_log_state["saved_level"] = sdk_logger.level
            if sdk_logger.getEffectiveLevel() < logging.INFO:
                sdk_logger.setLevel(logging.INFO)
        _sdk_log_state["count"] += 1
    try:
        yield
    finally:
        with _sdk_log_lock:
            _sdk_log_state["count"] -= 1
            if _sdk_log_state["count"] == 0:
                sdk_logger.setLevel(_sdk_log_state["saved_level"])


def _credential_shape(credential) -> str:
    """A non-sensitive description of a credential response for logging: the field
    NAMES present, never any value. The token in a credentials response is live
    secret material, and logging the body verbatim wrote a secret to the app log
    (CWE-532); this only ever exposes key names / the type name."""
    try:
        fields = credential.as_dict()
        if isinstance(fields, dict):
            return str(sorted(fields.keys()))
    except Exception:
        pass
    return type(credential).__name__


async def _fetch_db_credential(instance_name: str = "", endpoint_name: str = "") -> Optional[str]:
    """Fetch a Lakebase database credential via the Databricks SDK.

    Autoscaling uses ``w.postgres.generate_database_credential(endpoint)`` with an
    endpoint resource name. Provisioned Lakebase uses
    ``w.database.generate_database_credential(request_id, instance_names)`` with an
    instance name. Both run **SP-only** (``force_sp=True``, no OBO attempt) because
    the app service principal owns the Postgres role.

    The returned token is typically valid for ~60 minutes.
    """
    from server.sdk_client import async_call, workspace_client

    if not endpoint_name and not instance_name:
        logger.warning("_fetch_db_credential: endpoint_name and instance_name are empty")
        return None

    try:
        # SP-only (force_sp=True): the SP owns the Postgres role; never attempt OBO.
        wc = await workspace_client(force_sp=True)

        if endpoint_name:
            resource = f"endpoint '{endpoint_name}'"

            def _sdk_mint():
                return wc.postgres.generate_database_credential(endpoint_name)
        else:
            resource = f"instance '{instance_name}'"
            request_id = str(uuid.uuid4())

            def _sdk_mint():
                return wc.database.generate_database_credential(
                    request_id=request_id, instance_names=[instance_name]
                )

        def _mint():
            # Suppress the SDK's DEBUG response-body logging IN THIS WORKER THREAD,
            # so the credential token can never leak to the log (CWE-532) even if a
            # timeout orphans this thread after the event loop moved on.
            with _suppress_sdk_body_logging():
                return _sdk_mint()

        logger.info(f"Fetching SP-scoped Lakebase credential for {resource}")

        # Run the synchronous SDK call off the event loop, bounded to the same total
        # budget the aiohttp POST used; a timeout surfaces as asyncio.TimeoutError below.
        credential = await asyncio.wait_for(async_call(_mint), timeout=_CREDENTIAL_TIMEOUT_SECONDS)
        token = getattr(credential, "token", None)
        if not token:
            # Log the response SHAPE only — never the credential body (CWE-532).
            logger.warning("No token in Lakebase credential response (shape: %s)",
                           _credential_shape(credential))
            return None

        logger.info("Successfully obtained instance-scoped Lakebase credential")
        return token

    except asyncio.TimeoutError:
        logger.warning("Timeout fetching Lakebase credential")
        return None
    except Exception as e:
        logger.warning(f"Error fetching Lakebase credential: {e}")
        return None


_RESOURCE: dict | None = None


def _lakebase_resource() -> dict:
    """This app's own ``lakebase-db`` resource (read once).

    A Git deploy in the Apps UI sets no database, instance or endpoint name, so they come
    from the attached resource. Two kinds:

    - Provisioned (``database``): ``instance`` and ``database`` names.
    - Autoscaling (``postgres``, the default for a new Lakebase database): ``branch``
      (``projects/<p>/branches/<b>``) and ``database_resource`` (the database's resource
      name, not its Postgres name).

    Empty when not in a Databricks App or when the read fails. Read as the app service
    principal (a blocking SDK call: run it off the event loop). Holds no secret.
    """
    global _RESOURCE
    if _RESOURCE is None:
        found = {"instance": "", "database": "", "branch": "", "database_resource": ""}
        app_name = os.environ.get("DATABRICKS_APP_NAME", "")
        ok = True
        if app_name:
            try:
                from server.config import _get_workspace_client
                app = _get_workspace_client().apps.get(app_name)
                for resource in (app.resources or []):
                    if resource.name != "lakebase-db":
                        continue
                    if resource.database:
                        found = {**found, "instance": resource.database.instance_name or "",
                                 "database": resource.database.database_name or ""}
                    elif getattr(resource, "postgres", None):
                        found = {**found, "branch": resource.postgres.branch or "",
                                 "database_resource": resource.postgres.database or ""}
            except Exception as e:
                ok = False  # not cached: the next startup attempt reads it again
                logger.warning(f"Could not read the lakebase-db resource ({type(e).__name__}); "
                               "using the app settings and defaults")
        if ok:
            _RESOURCE = found
        return found
    return _RESOURCE


def _is_endpoint_name(value: str) -> bool:
    """True for an Autoscaling endpoint resource name (projects/<p>/branches/<b>/endpoints/<e>)."""
    return value.startswith("projects/") and "/endpoints/" in value


def _host_of(endpoint) -> str:
    """The host name of an Autoscaling endpoint object ("" when it has none yet)."""
    return getattr(getattr(getattr(endpoint, "status", None), "hosts", None), "host", "") or ""


def _endpoint_host(endpoint: str) -> str:
    """The host name of an Autoscaling endpoint, or "" when it can't be read (logged)."""
    try:
        from server.config import _get_workspace_client
        return _host_of(_get_workspace_client().postgres.get_endpoint(endpoint))
    except Exception as e:
        logger.warning(f"Could not read the Lakebase endpoint host ({type(e).__name__})")
        return ""


def _autoscaling_endpoint(branch: str, host: str = "") -> str:
    """The compute endpoint of an Autoscaling branch to mint a credential for.

    A read-write endpoint only (history writes need one): the one whose host is the one the
    app connects to, else the first. Returns "" (logged) when the branch has none or the list
    fails."""
    if not branch:
        return ""
    try:
        from server.config import _get_workspace_client
        endpoints = list(_get_workspace_client().postgres.list_endpoints(parent=branch))
    except Exception as e:
        logger.warning(f"Could not list the endpoints of the Lakebase branch ({type(e).__name__})")
        return ""

    def _read_write(e):
        kind = getattr(getattr(e, "status", None), "endpoint_type", None)
        return "READ_WRITE" in str(getattr(kind, "value", kind) or "")

    read_write = [e for e in endpoints if e.name and _read_write(e)]
    for e in read_write:
        if host and _host_of(e) == host:
            return e.name
    if read_write:
        return read_write[0].name
    logger.warning(f"The Lakebase branch has no read-write endpoint ({len(endpoints)} endpoint(s) listed)")
    return ""


def _postgres_database_name(database_resource: str) -> str:
    """The Postgres name of an Autoscaling database resource, or "" (logged)."""
    if not database_resource:
        return ""
    try:
        from server.config import _get_workspace_client
        db = _get_workspace_client().postgres.get_database(database_resource)
        for part in (getattr(db, "status", None), getattr(db, "spec", None)):
            name = getattr(part, "postgres_database", None)
            if name:
                return name
    except Exception as e:
        logger.warning(f"Could not read the Lakebase database name ({type(e).__name__})")
    return ""


_TARGET: dict | None = None


def _resolve_target() -> dict:
    """Where and how to connect: host, port, database, user, and the endpoint (Autoscaling) or
    instance (Provisioned) to mint a credential for. Resolved once per process (it makes
    blocking SDK calls, so init_pool runs it in a thread) and reused on every token refresh.

    Sources, first non-empty wins:
    - credential target: LAKEBASE_ENDPOINT_NAME; an Autoscaling `valueFrom` (LAKEBASE_HOST is
      then the endpoint name); the Autoscaling branch's read-write endpoint;
      LAKEBASE_INSTANCE_NAME; the Provisioned resource's instance. An attached Autoscaling
      resource is never paired with an instance credential.
    - host: LAKEBASE_HOST (unless it is an endpoint name), then PGHOST, then the endpoint's host.
    - database: LAKEBASE_DATABASE, PGDATABASE, the resource's database, the default.
    """
    from server.runtime_config import resolve_database, resolve_instance, resolve_lakebase_user
    res = _lakebase_resource()
    raw_host = os.environ.get("LAKEBASE_HOST") or os.environ.get("PGHOST", "")

    host, value_from_endpoint = raw_host, ""
    if _is_endpoint_name(raw_host):
        # `valueFrom: lakebase-db` on an Autoscaling resource gives the endpoint's resource
        # name, not a host name. The host is in PGHOST, which Apps injects for the resource.
        value_from_endpoint = raw_host
        pg_host = os.environ.get("PGHOST", "")
        host = pg_host if pg_host and not _is_endpoint_name(pg_host) else _endpoint_host(raw_host)

    # Credential endpoint, first non-empty: the app setting, the valueFrom endpoint, the
    # branch's endpoint for the host we connect to (or its read-write endpoint).
    endpoint, source = "", ""
    for candidate, label in (
        (lambda: os.environ.get("LAKEBASE_ENDPOINT_NAME", ""), "app setting LAKEBASE_ENDPOINT_NAME"),
        (lambda: value_from_endpoint, "lakebase-db resource (Autoscaling)"),
        (lambda: _autoscaling_endpoint(res["branch"], host), "lakebase-db resource (Autoscaling branch)"),
    ):
        endpoint = candidate()
        if endpoint:
            source = label
            break
    autoscaling = bool(endpoint or res["branch"])

    instance = ""
    if autoscaling:
        if endpoint:
            logger.info(f"Lakebase Autoscaling endpoint from {source}")
        else:
            logger.warning("A Lakebase Autoscaling database is attached, but no read-write endpoint was found "
                           "for it. Check that the branch has a running read-write compute endpoint.")
    else:
        instance, instance_source = resolve_instance(
            os.environ.get("LAKEBASE_INSTANCE_NAME", ""),
            res["instance"] if not os.environ.get("LAKEBASE_INSTANCE_NAME") else "",
        )
        logger.info(f"Lakebase instance from {instance_source}")

    # Labels say where a value came from. PGDATABASE and PGUSER are what Apps injects for
    # an attached database resource, so they are labelled "database resource".
    app_db, pg_db = os.environ.get("LAKEBASE_DATABASE", ""), os.environ.get("PGDATABASE", "")
    resource_db = "" if (app_db or pg_db) else (
        res["database"] or _postgres_database_name(res["database_resource"]))
    database, database_source = resolve_database(
        app_db or pg_db, resource_db,
        env_label="app setting" if app_db else "database resource",
        injected_label="lakebase-db resource lookup",
    )
    app_user, pg_user = os.environ.get("LAKEBASE_USER", ""), os.environ.get("PGUSER", "")
    user, user_source = resolve_lakebase_user(
        app_user or pg_user,
        os.environ.get("DATABRICKS_CLIENT_ID", ""),
        env_label="app setting" if app_user else "database resource",
    )
    logger.info(f"Lakebase database from {database_source}; Lakebase user from {user_source}")
    return {
        "host": host or "localhost",
        "port": int(os.environ.get("LAKEBASE_PORT") or os.environ.get("PGPORT", "5432")),
        "database": database,
        "user": user,
        "endpoint": endpoint,
        "instance": instance,
    }


async def _target() -> dict:
    """The connection target, resolved in a thread. Cached only when it names an endpoint or
    instance (or a password is set), so a transient failure is retried on the next start."""
    global _TARGET
    if _TARGET is not None:
        return _TARGET
    target = await asyncio.to_thread(_resolve_target)
    if target["endpoint"] or target["instance"] or os.environ.get("LAKEBASE_PASSWORD"):
        _TARGET = target
    return target


# `require` encrypts the connection but performs NO certificate or hostname check,
# so it does not protect the assessment history against an in-path attacker.
# `verify-full` is the default here; the escape hatch exists only for a deployment
# whose Lakebase endpoint presents a certificate outside the container's CA bundle.
LAKEBASE_SSL_MODE = os.environ.get("LAKEBASE_SSL_MODE", "verify-full")


def _ssl_arg():
    """The asyncpg ``ssl`` argument for LAKEBASE_SSL_MODE.

    asyncpg's string modes ``verify-ca``/``verify-full`` look for a CA cert at
    ``~/.postgresql/root.crt``, which the Databricks Apps runtime does not ship — so
    passing the bare string makes pool creation fail and silently disables history.
    The Lakebase endpoint presents a publicly-signed certificate, so for the verify
    modes we build an SSLContext from a trusted CA bundle (certifi if present, else
    the system store) and let asyncpg verify against it: real certificate (and, for
    verify-full, hostname) verification without needing a bundled root.crt. The
    non-verifying modes (``require``/``prefer``/``allow``/``disable``) pass through
    to asyncpg as-is."""
    mode = (LAKEBASE_SSL_MODE or "").lower()
    if mode not in ("verify-ca", "verify-full"):
        return LAKEBASE_SSL_MODE
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
    if mode == "verify-ca":
        # verify the chain but not the hostname (verify-full does both).
        ctx.check_hostname = False
    return ctx


# A Lakebase OAuth credential is valid for about 60 minutes. A new one is minted for new
# connections after this age; open connections stay authenticated.
CREDENTIAL_MAX_AGE = 45 * 60
_credential = {"token": "", "minted_at": 0.0, "retry_after": 0.0}
# After a failed mint, no new mint is tried for this long: a credentials call that keeps failing
# must not add a slow call to every request.
MINT_RETRY_SECONDS = 30


async def _mint_credential(config: dict) -> str:
    token = await _fetch_db_credential(instance_name=config["instance"], endpoint_name=config["endpoint"]) or ""
    if token:
        _credential.update(token=token, minted_at=time.time())
    else:
        _credential["retry_after"] = time.time() + MINT_RETRY_SECONDS
    return token


async def _connection_password() -> str:
    """The password for a new pool connection (asyncpg calls this for each one).

    Reuses the current credential while it is fresh, else mints a new one. If minting fails,
    the current credential is used: it stays valid for about 15 more minutes, and the next new
    connection tries again."""
    if _credential["token"] and time.time() - _credential["minted_at"] < CREDENTIAL_MAX_AGE:
        return _credential["token"]
    if time.time() < _credential["retry_after"]:
        return _credential["token"]
    token = await _mint_credential(await _target())
    if not token:
        logger.warning("Could not mint a new Lakebase credential; using the current one and retrying "
                       "on the next connection")
    return token or _credential["token"]


# Waits between attempts when a connection fails because the endpoint is still waking from
# scale-to-zero: three attempts in all. A failure after that is raised as before.
RETRY_DELAYS = (0.5, 1.0)
# The longest a single new connection may take to connect (TCP, TLS, auth). A wake from
# scale-to-zero holds the first connect open until the compute is up, so this must be long
# enough for a slow wake to finish inside one attempt; a shorter limit would fail a wake that
# succeeds with no limit at all. The retries then only add tolerance for refused or dropped
# connections. It bounds the connect only: waiting for a free pooled connection is never
# bounded, so a busy pool is not a connection failure.
CONNECT_TIMEOUT = 15.0


def _is_transient(exc: BaseException) -> bool:
    """True for a connection-level failure that a short wait can fix: the endpoint is waking,
    or the connection was dropped. Not auth failures, SQL errors, or TLS and DNS errors (a
    misconfiguration does not heal in a second)."""
    import asyncpg  # only reached with a running pool, so asyncpg is importable

    if isinstance(exc, (ssl.SSLError, socket.gaierror)):
        return False
    if isinstance(exc, (asyncio.TimeoutError, OSError)):
        return True
    return isinstance(exc, (asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError,
                            asyncpg.ConnectionDoesNotExistError))


async def _retried(call, what: str):
    """Await ``call()``; on a transient connection failure, wait and call it again.

    Only for a step that failed before any statement ran (a connect or a pool start), so a retry
    never repeats a write. Each retry logs one WARNING; a retry that succeeds logs one INFO."""
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        try:
            result = await call()
        except Exception as e:
            if attempt == attempts or not _is_transient(e):
                raise
            delay = RETRY_DELAYS[attempt - 1]
            logger.warning(f"{what} failed ({type(e).__name__}); the endpoint may be waking. "
                           f"Retrying (attempt {attempt + 1} of {attempts}) in {delay}s")
            await asyncio.sleep(delay)
        else:
            if attempt > 1:
                logger.info(f"{what} succeeded on attempt {attempt} of {attempts}")
            return result


@asynccontextmanager
async def lakebase_connection(pool):
    """A pooled connection for one operation, released on exit.

    A connect that fails while the endpoint wakes is retried (see _retried). Only the acquire is
    retried, never the statement, so a write is never sent twice. The credential is refreshed
    first, outside the connect timeout (see _refresh_credential)."""
    await _refresh_credential()

    async def enter():
        ctx = pool.acquire()
        return ctx, await ctx.__aenter__()

    ctx, conn = await _retried(enter, "Lakebase connection")
    try:
        yield conn
    finally:
        await ctx.__aexit__(None, None, None)


async def _refresh_credential() -> None:
    """Mint a fresh credential before a connection is made, outside the connect timeout.

    asyncpg awaits the password callable inside its connect timeout, so a slow credentials call
    made there would fail the connect. Here it cannot. Does nothing while the cached credential
    is fresh, after a recent failed mint, or when there is no endpoint or instance to mint for
    (the target is cached by init_pool whenever a pool uses the credential)."""
    target = _TARGET
    if target is None or not (target["endpoint"] or target["instance"]):
        return
    if _credential["token"] and time.time() - _credential["minted_at"] < CREDENTIAL_MAX_AGE:
        return
    if time.time() < _credential["retry_after"]:
        return
    await _mint_credential(target)


async def init_pool() -> None:
    """Create the asyncpg connection pool. Call during app startup."""
    global _pool
    try:
        import asyncpg

        config = await _target()
        password = os.environ.get("LAKEBASE_PASSWORD", "")

        # In a Databricks App with no explicit password, each new connection gets an OAuth
        # credential minted as the app service principal: for the Autoscaling endpoint, else
        # the Provisioned instance. The first one is minted now, so a failure shows at startup.
        if not password and os.environ.get("DATABRICKS_APP_NAME"):
            if not (config["endpoint"] or config["instance"]):
                logger.warning(
                    "Running in Databricks App but no Lakebase endpoint or instance was found "
                    "(LAKEBASE_ENDPOINT_NAME / LAKEBASE_INSTANCE_NAME empty, and the lakebase-db "
                    "resource gave neither); no Lakebase credential available"
                )
            elif await _mint_credential(config):
                password = _connection_password

        if not password:
            logger.warning(
                "Lakebase password not set and no instance credential available — "
                "assessment history will not persist"
            )
            _pool = None
            return

        logger.info(f"Connecting to Lakebase at {config['host']}:{config['port']}/{config['database']}")
        # The pool opens its first connections now, so a waking endpoint fails here: retry that.
        _pool = await _retried(
            lambda: asyncio.wait_for(
                asyncpg.create_pool(
                    host=config["host"],
                    port=config["port"],
                    database=config["database"],
                    user=config["user"],
                    password=password,
                    ssl=_ssl_arg(),
                    min_size=2,
                    max_size=10,
                    command_timeout=30,
                    # Idle connections are closed after 5 minutes, so reconnects pick up the
                    # current credential well within its lifetime.
                    max_inactive_connection_lifetime=300,
                    timeout=CONNECT_TIMEOUT,  # bounds each new connection's connect (see above)
                ),
                timeout=10,  # Don't hang for more than 10s on pool creation
            ),
            "Lakebase pool start",
        )
        logger.info("Lakebase connection pool initialized successfully")
    except Exception as e:
        logger.warning(f"Failed to initialize Lakebase pool (will fall back to SQL Warehouse): {e}")
        _pool = None
    if _pool is None:
        _forget_target()


def _forget_target() -> None:
    """Drop the cached target and resource, so the next start resolves them again."""
    global _TARGET, _RESOURCE
    _TARGET = _RESOURCE = None


async def close_pool() -> None:
    """Close the connection pool. Call during app shutdown."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
        logger.info("Lakebase connection pool closed")


def is_available() -> bool:
    """Check if Lakebase pool is available."""
    return _pool is not None


async def get_pool():
    """Get the connection pool. Returns None if unavailable."""
    return _pool


# The schema the history tables live in. Chosen once at startup (see prepare_history_schema).
_HISTORY_SCHEMA = LEGACY_SCHEMA


def history_table(table: str) -> str:
    """The schema-qualified name of a history table, in the schema chosen at startup."""
    from server.history_schema import qualified_table
    return qualified_table(_HISTORY_SCHEMA, table)


async def prepare_history_schema() -> str:
    """Choose the history schema and create it if it is new. Returns the schema name.

    Existing tables in public are kept (their history is already there). A new database
    gets its own schema, because the app's service principal may lack CREATE on public."""
    global _HISTORY_SCHEMA
    from server.history_schema import (HISTORY_SCHEMA, HISTORY_TABLES, choose_history_schema,
                                       legacy_probe_sql, quote_ident)
    pool = await get_pool()
    if pool is None:
        raise RuntimeError("Lakebase pool is not available")
    async with lakebase_connection(pool) as conn:
        row = await conn.fetchrow(legacy_probe_sql())
        schema, reason = choose_history_schema(HISTORY_TABLES if (row and row["legacy_present"]) else [])
        if schema != LEGACY_SCHEMA:
            await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_ident(HISTORY_SCHEMA)}")
    _HISTORY_SCHEMA = schema
    logger.info(f"Lakebase history schema: {schema} ({reason})")
    return schema


async def start_history() -> bool:
    """Start Lakebase history. Never raises: any failure leaves history off and the app running.

    Returns True when history is ready. Called at startup, so an error here must not stop
    the app from starting (the UI must still load)."""
    from server.config import USE_LAKEBASE
    if not USE_LAKEBASE:
        return False
    try:
        await init_pool()
        if not is_available():
            logger.warning("Lakebase pool unavailable — history/plans disabled")
            return False
        await prepare_history_schema()
        from server.snapshots import ensure_table as ensure_snapshots
        from server.plans import ensure_table as ensure_plans
        await ensure_snapshots()
        await ensure_plans()
        logger.info("Lakebase pool ready — assessment history + plans enabled")
        return True
    except Exception as e:
        logger.warning(f"Lakebase history is off: startup failed ({type(e).__name__}). "
                       "The app runs without history. Check the grants and the database.")
        try:
            await close_pool()
        except Exception:
            pass
        return False


async def execute_query(query: str, params: Optional[list] = None) -> list[dict]:
    """Execute a SQL query against Lakebase and return results as list of dicts."""
    if _pool is None:
        raise RuntimeError("Lakebase pool not initialized")

    async with lakebase_connection(_pool) as conn:
        if params:
            rows = await conn.fetch(query, *params)
        else:
            rows = await conn.fetch(query)
        return [dict(row) for row in rows]

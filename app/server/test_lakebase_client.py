"""Lakebase connection: Provisioned (`database`) and Autoscaling (`postgres`) lakebase-db resources."""
import asyncio
import logging
import os
import ssl
import threading
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg

from server import lakebase_client as lc

EP = "projects/gor/branches/production/endpoints/primary"
HOST = "ep-x.database.us-east-1.cloud.databricks.com"


def _endpoint(name, host, kind="ENDPOINT_TYPE_READ_WRITE"):
    return types.SimpleNamespace(name=name, status=types.SimpleNamespace(
        hosts=types.SimpleNamespace(host=host), endpoint_type=types.SimpleNamespace(value=kind)))


def _client(resources=(), endpoints=(), endpoint_host=HOST):
    w = MagicMock()
    w.apps.get.return_value = types.SimpleNamespace(resources=list(resources))
    w.postgres.list_endpoints.return_value = list(endpoints)
    w.postgres.get_endpoint.return_value = _endpoint(EP, endpoint_host)
    w.postgres.get_database.return_value = types.SimpleNamespace(
        status=types.SimpleNamespace(postgres_database="databricks_postgres"), spec=None)
    return w


def _postgres_resource(branch="projects/gor/branches/production"):
    return types.SimpleNamespace(name="lakebase-db", database=None, postgres=types.SimpleNamespace(
        branch=branch, database=f"{branch}/databases/databricks-postgres"))


def _database_resource():
    return types.SimpleNamespace(name="lakebase-db", postgres=None, database=types.SimpleNamespace(
        instance_name="ontos-lakebase", database_name="ontology_readiness_dev"))


class _Env:
    """Patch the app environment, the workspace client and the credential/pool calls."""

    def __init__(self, env, client):
        self.env, self.client = env, client

    def __enter__(self):
        lc._RESOURCE = None
        lc._TARGET = None
        lc._credential.update(token="", minted_at=0.0, retry_after=0.0)
        self.create_pool = AsyncMock(return_value=object())
        self.patches = [
            patch.dict(os.environ, {"DATABRICKS_APP_NAME": "gor-test", **self.env}, clear=True),
            patch("server.config._get_workspace_client", return_value=self.client),
            patch.object(lc, "_fetch_db_credential", AsyncMock(return_value="tok")),
            patch("asyncpg.create_pool", self.create_pool),
            patch.object(lc, "RETRY_DELAYS", (0.0, 0.0)),  # no real waits in the retry tests
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *a):
        for p in reversed(self.patches):
            p.stop()
        lc._RESOURCE = None
        lc._TARGET = None
        lc._pool = None
        lc._credential.update(token="", minted_at=0.0, retry_after=0.0)

    def run(self):
        asyncio.run(lc.init_pool())
        return lc._fetch_db_credential.await_args, self.create_pool.await_args


class EndpointNameTest(unittest.TestCase):
    def test_recognises_an_endpoint_resource_name(self):
        self.assertTrue(lc._is_endpoint_name(EP))
        self.assertFalse(lc._is_endpoint_name(HOST))
        self.assertFalse(lc._is_endpoint_name("projects/gor/branches/production"))


class AutoscalingTest(unittest.TestCase):
    def test_value_from_endpoint_is_the_credential_endpoint_and_pghost_the_host(self):
        # A Git deploy with an Autoscaling resource: valueFrom gives the endpoint name.
        env = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "databricks_postgres", "PGUSER": "sp-id"}
        with _Env(env, _client([_postgres_resource()])) as e:
            cred, pool = e.run()
        self.assertEqual(cred.kwargs["endpoint_name"], EP)
        self.assertEqual(pool.kwargs["host"], HOST)
        self.assertEqual(pool.kwargs["database"], "databricks_postgres")

    def test_without_pghost_the_host_is_read_from_the_endpoint(self):
        with _Env({"LAKEBASE_HOST": EP, "PGDATABASE": "d", "PGUSER": "u"}, _client([_postgres_resource()])) as e:
            _, pool = e.run()
        self.assertEqual(pool.kwargs["host"], HOST)

    def test_branch_endpoints_are_used_when_value_from_is_a_host(self):
        endpoints = [_endpoint("projects/gor/branches/production/endpoints/ro", "ro.host", "ENDPOINT_TYPE_READ_ONLY"),
                     _endpoint(EP, HOST)]
        with _Env({"LAKEBASE_HOST": HOST, "PGDATABASE": "d", "PGUSER": "u"},
                  _client([_postgres_resource()], endpoints)) as e:
            cred, pool = e.run()
        self.assertEqual(cred.kwargs["endpoint_name"], EP)  # the endpoint of the host we connect to
        self.assertEqual(pool.kwargs["host"], HOST)

    def test_an_explicit_endpoint_setting_wins(self):
        with _Env({"LAKEBASE_HOST": EP, "PGHOST": HOST, "LAKEBASE_ENDPOINT_NAME": "projects/o/branches/b/endpoints/e",
                   "PGDATABASE": "d", "PGUSER": "u"}, _client([_postgres_resource()])) as e:
            cred, _ = e.run()
        self.assertEqual(cred.kwargs["endpoint_name"], "projects/o/branches/b/endpoints/e")


class AutoscalingEndpointChoiceTest(unittest.TestCase):
    RO = _endpoint("projects/gor/branches/production/endpoints/ro", "ro.host", "ENDPOINT_TYPE_READ_ONLY")
    RW = _endpoint("projects/gor/branches/production/endpoints/rw", "rw.host")

    def _pick(self, endpoints, host="", error=None):
        w = _client(endpoints=endpoints)
        if error:
            w.postgres.list_endpoints.side_effect = error
        with patch("server.config._get_workspace_client", return_value=w):
            return lc._autoscaling_endpoint("projects/gor/branches/production", host)

    def test_a_host_match_counts_only_for_a_read_write_endpoint(self):
        self.assertEqual(self._pick([self.RW, self.RO], host="ro.host"), self.RW.name)
        rw2 = _endpoint("projects/gor/branches/production/endpoints/rw2", "rw2.host")
        self.assertEqual(self._pick([self.RW, rw2], host="rw2.host"), rw2.name)

    def test_read_write_beats_list_order(self):
        self.assertEqual(self._pick([self.RO, self.RW], host="other.host"), self.RW.name)

    def test_never_a_random_read_only_endpoint(self):
        self.assertEqual(self._pick([self.RO]), "")

    def test_empty_branch_or_list_error_gives_nothing(self):
        self.assertEqual(self._pick([]), "")
        self.assertEqual(self._pick([self.RW], error=RuntimeError("403")), "")
        self.assertEqual(lc._autoscaling_endpoint("", "x"), "")


class AutoscalingResolutionTest(unittest.TestCase):
    def test_database_name_comes_from_the_resource_when_pgdatabase_is_missing(self):
        with _Env({"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGUSER": "u"}, _client([_postgres_resource()])) as e:
            _, pool = e.run()
        self.assertEqual(pool.kwargs["database"], "databricks_postgres")
        e.client.postgres.get_database.assert_called_once_with(
            "projects/gor/branches/production/databases/databricks-postgres")

    def test_a_leftover_instance_setting_doesnt_beat_an_autoscaling_resource(self):
        with _Env({"LAKEBASE_HOST": HOST, "LAKEBASE_INSTANCE_NAME": "ontos-lakebase", "PGDATABASE": "d",
                   "PGUSER": "u"}, _client([_postgres_resource()], [_endpoint(EP, HOST)])) as e:
            cred, _ = e.run()
        self.assertEqual((cred.kwargs["endpoint_name"], cred.kwargs["instance_name"]), (EP, ""))

    def test_the_target_is_resolved_once_and_reused_on_refresh(self):
        with _Env({"LAKEBASE_HOST": HOST, "PGDATABASE": "d", "PGUSER": "u"},
                  _client([_postgres_resource()], [_endpoint(EP, HOST)])) as e:
            asyncio.run(lc.init_pool())
            asyncio.run(lc.init_pool())
            self.assertEqual(e.client.postgres.list_endpoints.call_count, 1)

    def test_an_autoscaling_resource_without_an_endpoint_gets_no_instance_credential(self):
        with _Env({"LAKEBASE_HOST": HOST, "LAKEBASE_INSTANCE_NAME": "ontos-lakebase", "PGDATABASE": "d",
                   "PGUSER": "u"}, _client([_postgres_resource()], [])):
            asyncio.run(lc.init_pool())
            lc._fetch_db_credential.assert_not_awaited()  # never an instance credential
            self.assertIsNone(lc._pool)

    def test_a_failed_start_forgets_the_target(self):
        with _Env({"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"},
                  _client([_postgres_resource()])) as e:
            e.create_pool.side_effect = OSError("Name or service not known")
            asyncio.run(lc.init_pool())
            self.assertIsNone(lc._pool)
            self.assertIsNone(lc._TARGET)

    def test_a_failed_lookup_is_not_cached(self):
        w = _client([_postgres_resource()], [_endpoint(EP, HOST)])
        w.postgres.list_endpoints.side_effect = [RuntimeError("starting"), [_endpoint(EP, HOST)]]
        with _Env({"LAKEBASE_HOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}, w):
            asyncio.run(lc.init_pool())
            self.assertIsNone(lc._pool)
            asyncio.run(lc.init_pool())  # e.g. the next start: resolved again, now it works
            self.assertIsNotNone(lc._pool)

    def test_pghost_holding_an_endpoint_name_is_not_used_as_the_host(self):
        with _Env({"PGHOST": EP, "PGDATABASE": "d", "PGUSER": "u"}, _client([_postgres_resource()])) as e:
            cred, pool = e.run()
        self.assertEqual(cred.kwargs["endpoint_name"], EP)
        self.assertEqual(pool.kwargs["host"], HOST)  # read from the endpoint


class CredentialTest(unittest.TestCase):
    ENV = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}

    def test_the_pool_mints_a_credential_per_new_connection(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            _, pool = e.run()
            self.assertIs(pool.kwargs["password"], lc._connection_password)
            self.assertEqual(pool.kwargs["max_inactive_connection_lifetime"], 300)
            self.assertEqual(asyncio.run(lc._connection_password()), "tok")
            self.assertEqual(lc._fetch_db_credential.await_count, 1)  # still fresh: reused

    def test_an_old_credential_is_replaced_for_new_connections(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            e.run()
            lc._credential["minted_at"] -= lc.CREDENTIAL_MAX_AGE + 1
            lc._fetch_db_credential.return_value = "tok2"
            self.assertEqual(asyncio.run(lc._connection_password()), "tok2")

    def test_a_failed_re_mint_keeps_the_current_credential(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            e.run()
            lc._credential["minted_at"] -= lc.CREDENTIAL_MAX_AGE + 1
            lc._fetch_db_credential.return_value = None
            self.assertEqual(asyncio.run(lc._connection_password()), "tok")

    def test_no_first_credential_means_no_pool(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            lc._fetch_db_credential.return_value = None
            asyncio.run(lc.init_pool())
            self.assertIsNone(lc._pool)
            e.create_pool.assert_not_awaited()


class _Conn:
    """A connection object the fake pool hands out (only identity matters)."""


class _FakePool:
    """Stands in for an asyncpg pool: each acquire() gives the next outcome (a connection, or an
    exception to raise). Records the acquire timeouts and the released connections. ``wait``
    is how long acquire blocks before it yields (a busy pool); a ``timeout`` shorter than that
    fails it, as asyncpg does."""

    def __init__(self, outcomes, wait=0.0, password=None):
        self.outcomes = list(outcomes)
        self.wait = wait
        self.password = password  # asyncpg calls it inside the connect timeout for a new connection
        self.timeouts, self.released = [], []

    def acquire(self, timeout=None):
        self.timeouts.append(timeout)
        return _FakeAcquire(self, self.outcomes.pop(0))


class _FakeAcquire:
    def __init__(self, pool, outcome):
        self.pool, self.outcome, self.conn = pool, outcome, None

    async def __aenter__(self):
        timeout = self.pool.timeouts[-1]
        if timeout is not None and self.pool.wait > timeout:
            raise asyncio.TimeoutError()
        await asyncio.sleep(self.pool.wait)
        if self.pool.password is not None:
            await asyncio.wait_for(self.pool.password(), lc.CONNECT_TIMEOUT)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        self.conn = self.outcome
        return self.conn

    async def __aexit__(self, *exc):
        self.pool.released.append(self.conn)


class ConnectionRetryTest(unittest.TestCase):
    def setUp(self):
        self.conn = _Conn()
        self.patch = patch.object(lc, "RETRY_DELAYS", (0.0, 0.0))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        lc._pool = None

    def _run_op(self, pool):
        async def op():
            async with lc.lakebase_connection(pool) as conn:
                return conn
        return asyncio.run(op())

    def test_a_connect_refused_while_the_endpoint_wakes_is_retried_then_succeeds(self):
        pool = _FakePool([ConnectionRefusedError("waking"), self.conn])
        with self.assertLogs(lc.logger, "INFO") as logs:
            got = self._run_op(pool)
        self.assertIs(got, self.conn)
        self.assertEqual(pool.released, [self.conn])  # released after use
        self.assertEqual(pool.timeouts, [None, None])  # acquire itself is never bounded
        warnings = [r for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)  # one WARNING per retried failure
        self.assertIn("attempt 2 of 3", warnings[0].getMessage())
        self.assertTrue(any("succeeded on attempt 2" in r.getMessage() for r in logs.records))

    def test_each_transient_kind_is_retried(self):
        for error in (asyncio.TimeoutError(), OSError("reset"), asyncpg.CannotConnectNowError("starting"),
                      asyncpg.TooManyConnectionsError("full"), asyncpg.ConnectionDoesNotExistError("gone")):
            with self.subTest(error=type(error).__name__):
                pool = _FakePool([error, self.conn])
                with self.assertLogs(lc.logger, "WARNING"):
                    self.assertIs(self._run_op(pool), self.conn)
                self.assertEqual(len(pool.timeouts), 2)

    def test_an_auth_failure_is_not_retried(self):
        pool = _FakePool([asyncpg.InvalidPasswordError("bad token"), self.conn])
        with self.assertRaises(asyncpg.InvalidPasswordError):
            self._run_op(pool)
        self.assertEqual(len(pool.timeouts), 1)

    def test_sql_and_tls_errors_are_not_retried(self):
        for error in (asyncpg.InsufficientPrivilegeError("no grant"), asyncpg.PostgresSyntaxError("bad sql"),
                      ssl.SSLError("certificate verify failed")):
            with self.subTest(error=type(error).__name__):
                pool = _FakePool([error, self.conn])
                with self.assertRaises(type(error)):
                    self._run_op(pool)
                self.assertEqual(len(pool.timeouts), 1)

    def test_exhausted_retries_raise_after_three_attempts(self):
        pool = _FakePool([ConnectionRefusedError("down")] * 3)
        with self.assertLogs(lc.logger, "WARNING") as warnings:
            with self.assertRaises(ConnectionRefusedError):
                self._run_op(pool)
        self.assertEqual(len(pool.timeouts), 3)
        self.assertEqual(len(warnings.records), 2)  # the last failure is raised, not logged here

    def test_a_slow_credential_mint_does_not_fail_the_connect(self):
        # The cached credential is stale and the credentials call is slower than the connect bound.
        # The mint runs before the connect, so the connect still succeeds.
        async def slow_mint(**kwargs):
            await asyncio.sleep(0.05)
            return "fresh"

        pool = _FakePool([self.conn], password=lc._connection_password)
        env = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}
        with _Env(env, _client([_postgres_resource()])), \
                patch.object(lc, "CONNECT_TIMEOUT", 0.01), patch.object(lc, "_fetch_db_credential", slow_mint):
            lc._TARGET = {"host": HOST, "port": 5432, "database": "d", "user": "u", "endpoint": EP, "instance": ""}
            lc._credential.update(token="old", minted_at=0.0)  # older than CREDENTIAL_MAX_AGE
            self.assertIs(self._run_op(pool), self.conn)
            self.assertEqual(lc._credential["token"], "fresh")

    def test_a_failed_mint_is_not_retried_during_the_cooldown(self):
        mint = AsyncMock(return_value=None)
        env = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}
        with _Env(env, _client([_postgres_resource()])), patch.object(lc, "_fetch_db_credential", mint):
            lc._TARGET = {"host": HOST, "port": 5432, "database": "d", "user": "u", "endpoint": EP, "instance": ""}
            lc._credential.update(token="old", minted_at=0.0)
            asyncio.run(lc._refresh_credential())
            asyncio.run(lc._refresh_credential())  # within MINT_RETRY_SECONDS: no second call
            self.assertEqual(mint.await_count, 1)
            self.assertEqual(lc._credential["token"], "old")  # a failed mint keeps the current one

    def test_a_new_connection_does_not_repeat_a_failed_mint_during_the_cooldown(self):
        mint = AsyncMock(side_effect=[None, "fresh"])
        env = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}
        with _Env(env, _client([_postgres_resource()])), patch.object(lc, "_fetch_db_credential", mint):
            lc._TARGET = {"host": HOST, "port": 5432, "database": "d", "user": "u", "endpoint": EP, "instance": ""}
            lc._credential.update(token="old", minted_at=0.0)  # stale
            self.assertEqual(asyncio.run(lc._connection_password()), "old")  # the mint fails: current kept
            self.assertEqual(asyncio.run(lc._connection_password()), "old")  # cooldown: no second mint
            self.assertEqual(mint.await_count, 1)
            lc._credential["retry_after"] = time.time() - 1  # the cooldown has passed
            self.assertEqual(asyncio.run(lc._connection_password()), "fresh")
            self.assertEqual(mint.await_count, 2)

    def test_a_busy_pool_is_waited_for_not_treated_as_a_connection_failure(self):
        # The pool yields a connection only after longer than the connect bound: pool contention.
        # It must succeed on the first attempt, with no retry and no WARNING.
        pool = _FakePool([self.conn], wait=0.05)
        with patch.object(lc, "CONNECT_TIMEOUT", 0.01), patch.object(lc.logger, "warning") as warning:
            self.assertIs(self._run_op(pool), self.conn)
        self.assertEqual(pool.timeouts, [None])
        warning.assert_not_called()

    def test_a_caller_still_degrades_to_empty_when_retries_are_exhausted(self):
        from server import snapshots
        lc._pool = _FakePool([ConnectionRefusedError("down")] * 3)
        with patch.object(snapshots, "USE_LAKEBASE", True), self.assertLogs("server.snapshots", "WARNING") as logs:
            self.assertEqual(asyncio.run(snapshots.list_snapshots("someone@example.com")), [])
        self.assertIn("list_snapshots failed", logs.output[0])


    def test_a_query_without_a_pool_raises(self):
        lc._pool = None
        with self.assertRaises(RuntimeError):
            asyncio.run(lc.execute_query("SELECT 1"))


class PoolStartRetryTest(unittest.TestCase):
    ENV = {"LAKEBASE_HOST": EP, "PGHOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}

    def test_a_pool_start_that_fails_while_the_endpoint_wakes_is_retried(self):
        pool = object()
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            e.create_pool.side_effect = [ConnectionRefusedError("waking"), pool]
            asyncio.run(lc.init_pool())
            self.assertIs(lc._pool, pool)
        self.assertEqual(e.create_pool.await_count, 2)

    def test_new_connections_are_bounded_by_the_connect_timeout(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            asyncio.run(lc.init_pool())
        self.assertEqual(e.create_pool.await_args.kwargs["timeout"], lc.CONNECT_TIMEOUT)

    def test_a_pool_start_with_bad_auth_is_not_retried(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            e.create_pool.side_effect = asyncpg.InvalidPasswordError("bad token")
            asyncio.run(lc.init_pool())
            self.assertIsNone(lc._pool)
        self.assertEqual(e.create_pool.await_count, 1)

    def test_a_pool_that_never_starts_is_forgotten_after_the_retries(self):
        with _Env(self.ENV, _client([_postgres_resource()])) as e:
            e.create_pool.side_effect = ConnectionRefusedError("down")
            asyncio.run(lc.init_pool())
            self.assertIsNone(lc._pool)
            self.assertIsNone(lc._TARGET)
            self.assertEqual(e.create_pool.await_count, 3)


class CredentialMintSdkTest(unittest.IsolatedAsyncioTestCase):
    """The SDK-based, SP-only credential mint (``_fetch_db_credential``).

    The rest of the module patches ``_fetch_db_credential`` wholesale; these tests
    exercise the real SDK transport by faking ``server.sdk_client`` instead."""

    INSTANCE = "ontos-lakebase"

    @staticmethod
    def _wc(token="tok"):
        """A fake WorkspaceClient whose both credential APIs return ``token``."""
        wc = MagicMock()
        cred = types.SimpleNamespace(token=token)
        wc.postgres.generate_database_credential.return_value = cred
        wc.database.generate_database_credential.return_value = cred
        return wc

    @staticmethod
    def _passthrough_async_call():
        async def _call(fn, *args, **kwargs):  # mirrors sdk_client.async_call's contract
            return fn(*args, **kwargs)
        return _call

    def _patch(self, wc, async_call=None):
        client = AsyncMock(return_value=wc)
        return client, [
            patch("server.sdk_client.workspace_client", client),
            patch("server.sdk_client.async_call", async_call or self._passthrough_async_call()),
        ]

    async def test_autoscaling_path_calls_postgres_generate_with_the_endpoint(self):
        wc = self._wc()
        client, patches = self._patch(wc)
        with patches[0], patches[1]:
            token = await lc._fetch_db_credential(endpoint_name=EP)
        self.assertEqual(token, "tok")
        wc.postgres.generate_database_credential.assert_called_once_with(EP)
        wc.database.generate_database_credential.assert_not_called()

    async def test_provisioned_path_calls_database_generate_with_instance_names(self):
        wc = self._wc()
        client, patches = self._patch(wc)
        with patches[0], patches[1]:
            token = await lc._fetch_db_credential(instance_name=self.INSTANCE)
        self.assertEqual(token, "tok")
        wc.database.generate_database_credential.assert_called_once()
        kwargs = wc.database.generate_database_credential.call_args.kwargs
        self.assertEqual(kwargs["instance_names"], [self.INSTANCE])
        self.assertTrue(kwargs.get("request_id"))  # a request id is always sent
        wc.postgres.generate_database_credential.assert_not_called()

    async def test_the_mint_is_sp_only_no_obo_on_both_paths(self):
        for kwargs in ({"endpoint_name": EP}, {"instance_name": self.INSTANCE}):
            with self.subTest(**kwargs):
                client, patches = self._patch(self._wc())
                with patches[0], patches[1]:
                    await lc._fetch_db_credential(**kwargs)
                # force_sp=True → the SP identity, never an OBO attempt.
                client.assert_awaited_once_with(force_sp=True)

    async def test_a_timeout_surfaces_as_the_existing_error(self):
        async def slow_call(fn, *args, **kwargs):
            await asyncio.sleep(0.05)
            return fn(*args, **kwargs)

        client, patches = self._patch(self._wc(), async_call=slow_call)
        with patches[0], patches[1], patch.object(lc, "_CREDENTIAL_TIMEOUT_SECONDS", 0.01), \
                self.assertLogs(lc.logger, "WARNING") as logs:
            token = await lc._fetch_db_credential(endpoint_name=EP)
        self.assertIsNone(token)  # the 10s bound surfaces as None, as the aiohttp path did
        self.assertTrue(any("Timeout fetching Lakebase credential" in r.getMessage() for r in logs.records))

    async def test_a_missing_token_logs_shape_only_never_the_body(self):
        class _Cred:  # a credentials response that carries no usable token
            token = ""

            def as_dict(self):
                return {"expire_time": "2026-01-01T00:00:00Z"}

        wc = MagicMock()
        wc.postgres.generate_database_credential.return_value = _Cred()
        client, patches = self._patch(wc)
        with patches[0], patches[1], self.assertLogs(lc.logger, "WARNING") as logs:
            token = await lc._fetch_db_credential(endpoint_name=EP)
        self.assertIsNone(token)
        msg = logs.records[-1].getMessage()
        self.assertIn("expire_time", msg)  # the field NAMES (shape) are logged
        self.assertNotIn("token", msg.replace("No token", ""))  # never the token key's value/material

    async def test_both_args_empty_mints_nothing(self):
        client, patches = self._patch(self._wc())
        with patches[0], patches[1]:
            token = await lc._fetch_db_credential()
        self.assertIsNone(token)
        client.assert_not_awaited()  # no client built, no mint attempted

    async def test_sdk_debug_response_body_logging_cannot_leak_the_token(self):
        # The real risk the aiohttp->SDK migration introduced: with the
        # `databricks.sdk` logger at DEBUG, the SDK transport logs the full HTTP
        # response body, and its redactor does NOT mask the credential `token`
        # field. Simulate that transport log and assert the guard suppresses it.
        SECRET = "dapi-leaky-token-from-sdk-transport-123"
        sdk_logger = logging.getLogger("databricks.sdk")

        def _generate(*args, **kwargs):
            # Mimic databricks/sdk/_base_client.py::_record_request_log emitting the
            # (unredacted) body on the databricks.sdk logger at DEBUG.
            sdk_logger.debug('< {\n<   "token": "%s"\n< }', SECRET)
            return types.SimpleNamespace(token=SECRET)

        wc = MagicMock()
        wc.postgres.generate_database_credential.side_effect = _generate

        captured = []

        class _Capture(logging.Handler):
            def emit(self, record):
                captured.append(record)

        handler = _Capture()
        prior_level, prior_propagate = sdk_logger.level, sdk_logger.propagate
        sdk_logger.addHandler(handler)
        sdk_logger.setLevel(logging.DEBUG)   # SDK debug logging ENABLED — the risky config
        sdk_logger.propagate = False
        try:
            client, patches = self._patch(wc)
            with patches[0], patches[1]:
                token = await lc._fetch_db_credential(endpoint_name=EP)
            # The guard restored the level it found (DEBUG) — not left muted at INFO.
            self.assertEqual(sdk_logger.getEffectiveLevel(), logging.DEBUG)
        finally:
            sdk_logger.removeHandler(handler)
            sdk_logger.setLevel(prior_level)
            sdk_logger.propagate = prior_propagate

        self.assertEqual(token, SECRET)  # the caller still receives the real token
        self.assertEqual(captured, [])   # but the SDK's DEBUG body log was suppressed
        for r in captured:
            self.assertNotIn(SECRET, r.getMessage())

    def test_overlapping_mints_never_leak_and_restore_the_level(self):
        # Mints CAN overlap (multiple users / credential refreshes), and the guard
        # mutates the process-wide `databricks.sdk` logger level, so it must be
        # concurrency-safe. This models two _mint() calls on separate threads whose
        # guard windows overlap: A enters first (so A is the thread that lifts the
        # level), B enters while A is still inside, A exits, then B emits its
        # token-bearing body log while still in-flight. A racy (non-refcounted)
        # guard both leaks B's token (A's exit restored DEBUG mid-overlap) and
        # leaves the logger permanently at INFO (A's saved level lost).
        SECRET = "dapi-overlap-race-token-abc"
        sdk_logger = logging.getLogger("databricks.sdk")

        append_lock = threading.Lock()
        captured = []

        class _Capture(logging.Handler):
            def emit(self, record):
                with append_lock:
                    captured.append(record)

        a_entered = threading.Event()
        b_entered = threading.Event()
        a_exited = threading.Event()
        errors = []

        def thread_a():
            try:
                with lc._suppress_sdk_body_logging():
                    a_entered.set()                 # A entered first → A lifts the level
                    if not b_entered.wait(timeout=5):
                        errors.append("B never entered its guard")
                # A's guard has now exited.
            except Exception as exc:  # pragma: no cover - surfaced via errors
                errors.append(f"A: {exc!r}")
            finally:
                a_exited.set()

        def thread_b():
            try:
                if not a_entered.wait(timeout=5):
                    errors.append("A never entered its guard")
                with lc._suppress_sdk_body_logging():
                    b_entered.set()                 # B enters while A is still inside
                    if not a_exited.wait(timeout=5):
                        errors.append("A's guard never exited")
                    # A has exited; a racy guard is back at DEBUG here, so this
                    # token-bearing body log would leak.
                    sdk_logger.debug('< {\n<   "token": "%s"\n< }', SECRET)
            except Exception as exc:  # pragma: no cover - surfaced via errors
                errors.append(f"B: {exc!r}")

        handler = _Capture()
        prior_level, prior_propagate = sdk_logger.level, sdk_logger.propagate
        sdk_logger.addHandler(handler)
        sdk_logger.setLevel(logging.DEBUG)   # SDK debug logging ENABLED
        sdk_logger.propagate = False
        try:
            ta, tb = threading.Thread(target=thread_a), threading.Thread(target=thread_b)
            tb.start()
            ta.start()
            ta.join(10)
            tb.join(10)
            final_level = sdk_logger.level
        finally:
            sdk_logger.removeHandler(handler)
            sdk_logger.setLevel(prior_level)
            sdk_logger.propagate = prior_propagate

        self.assertEqual(errors, [])
        self.assertEqual(captured, [], "overlapping mint leaked the token into SDK DEBUG logs")
        self.assertEqual(final_level, logging.DEBUG, "guard left the databricks.sdk level corrupted")

    async def test_the_guard_restores_the_sdk_logger_level_on_exception(self):
        sdk_logger = logging.getLogger("databricks.sdk")
        wc = MagicMock()
        wc.postgres.generate_database_credential.side_effect = RuntimeError("boom")

        prior_level = sdk_logger.level
        sdk_logger.setLevel(logging.DEBUG)
        try:
            client, patches = self._patch(wc)
            with patches[0], patches[1]:
                token = await lc._fetch_db_credential(endpoint_name=EP)
            self.assertIsNone(token)  # the error degrades gracefully to None
            # Even though the SDK call raised, the guard's finally restored DEBUG.
            self.assertEqual(sdk_logger.getEffectiveLevel(), logging.DEBUG)
        finally:
            sdk_logger.setLevel(prior_level)

    async def test_no_log_record_ever_contains_the_token_material(self):
        SECRET = "dapi-super-secret-credential-material-xyz"
        for kwargs in ({"endpoint_name": EP}, {"instance_name": self.INSTANCE}):
            with self.subTest(**kwargs):
                client, patches = self._patch(self._wc(token=SECRET))
                with patches[0], patches[1], self.assertLogs(lc.logger, "INFO") as logs:
                    token = await lc._fetch_db_credential(**kwargs)
                self.assertEqual(token, SECRET)  # the caller still receives the real token
                for r in logs.records:
                    self.assertNotIn(SECRET, r.getMessage())  # but it is never logged (CWE-532)


class ProvisionedTest(unittest.TestCase):
    def test_provisioned_resource_still_uses_the_instance(self):
        with _Env({"LAKEBASE_HOST": "instance-x.database.cloud.databricks.com", "PGDATABASE": "ontology_readiness_dev",
                   "PGUSER": "u"}, _client([_database_resource()])) as e:
            cred, pool = e.run()
        self.assertEqual(cred.kwargs["instance_name"], "ontos-lakebase")
        self.assertEqual(cred.kwargs["endpoint_name"], "")
        self.assertEqual(pool.kwargs["host"], "instance-x.database.cloud.databricks.com")

    def test_no_resource_means_no_credential(self):
        with _Env({"LAKEBASE_HOST": HOST, "PGDATABASE": "d", "PGUSER": "u"}, _client([])):
            asyncio.run(lc.init_pool())
            lc._fetch_db_credential.assert_not_awaited()
            self.assertIsNone(lc._pool)


if __name__ == "__main__":
    unittest.main()

"""Tests for the SDK-backed Unity Catalog binding resolution (issue #60, phase 1).

These prove the transport migration preserves the app's identity model and does
not change its event-loop / latency behavior:

* ``_build_client`` selects the SAME identity ``get_auth_headers`` would — the
  forwarded viewer token (OBO) when present, the app service principal otherwise,
  and the SP under the ``FORCE_SP`` deploy knob.
* The SP path reproduces ``get_auth_headers``'s credential PRECEDENCE exactly
  (injected ``DATABRICKS_TOKEN`` → ``w.config.token`` → OAuth/authenticate()), so
  a token wins over OAuth just as it did on the old ``aiohttp`` path.
* ``workspace_client`` builds off the event loop under a hard wall-clock
  deadline — a slow/hanging discovery fails fast and never blocks a concurrent
  coroutine, and reused worker threads / concurrent viewers never leak tokens.
* ``accessible_catalogs`` / ``all_catalogs`` run as that ambient identity (no
  ``force_sp``, no SP retry), record it, and degrade gracefully on failure.
"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from databricks.sdk.service.catalog import (
    CatalogInfo,
    IsolationMode,
    WorkspaceBinding,
    WorkspaceBindingBindingType,
)

from server import bindings, config, sdk_client
from server.config import set_user_token
from server.sql_client import resolved_identity, start_identity_capture


def _fake_client(catalogs=None, bindings_by_catalog=None, catalogs_error=None, bindings_errors=None):
    """A stand-in WorkspaceClient exposing just ``catalogs.list`` and
    ``workspace_bindings.get_bindings`` with scripted results/errors."""
    bindings_by_catalog = bindings_by_catalog or {}
    bindings_errors = bindings_errors or set()
    wc = MagicMock()

    def _list():
        if catalogs_error is not None:
            raise catalogs_error
        return list(catalogs or [])

    wc.catalogs.list.side_effect = _list

    def _get_bindings(securable_type, securable_name, **kwargs):
        assert securable_type == "catalog"
        if securable_name in bindings_errors:
            raise RuntimeError("bindings denied")
        return list(bindings_by_catalog.get(securable_name, []))

    wc.workspace_bindings.get_bindings.side_effect = _get_bindings
    return wc


def _fake_cached(token=None, host="https://cached"):
    """A stand-in cached SP client with an explicit ``config.token``/``config.host``
    (a bare MagicMock's ``.config.token`` would be a truthy Mock and mis-trigger
    the PAT branch)."""
    cached = MagicMock()
    cached.config.token = token
    cached.config.host = host
    return cached


class BuildClientIdentityTest(unittest.TestCase):
    def tearDown(self):
        set_user_token(None)

    def test_obo_builds_viewer_token_client(self):
        set_user_token("viewer-token")
        with patch.object(sdk_client, "get_workspace_host", return_value="https://ws"), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "WorkspaceClient") as wsc, \
             patch.object(sdk_client, "_get_workspace_client") as sp:
            out = sdk_client._build_client()
        sp.assert_not_called()  # OBO, not the SP client
        _, kwargs = cfg.call_args
        self.assertEqual(kwargs["token"], "viewer-token")
        self.assertEqual(kwargs["auth_type"], "pat")
        self.assertEqual(kwargs["host"], "https://ws")
        self.assertIs(out, wsc.return_value)

    def test_force_sp_uses_sp_client_even_with_token(self):
        set_user_token("viewer-token")
        with patch.dict("os.environ", {}, clear=True), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client", return_value=_fake_cached(token=None)) as sp:
            out = sdk_client._build_client(force_sp=True)
        cfg.assert_not_called()  # no per-request client built; OAuth via cached
        self.assertIs(out, sp.return_value)

    def test_no_token_uses_sp_client(self):
        set_user_token(None)
        with patch.dict("os.environ", {}, clear=True), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client", return_value=_fake_cached(token=None)) as sp:
            out = sdk_client._build_client()
        cfg.assert_not_called()
        self.assertIs(out, sp.return_value)

    def test_force_sp_env_knob_forces_sp(self):
        # FORCE_SP makes get_user_token() return None app-wide, so even a forwarded
        # token resolves to the SP — SP-only mode honored exactly as for REST.
        set_user_token("viewer-token")
        with patch.object(config, "FORCE_SP", True), \
             patch.dict("os.environ", {}, clear=True), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client", return_value=_fake_cached(token=None)) as sp:
            out = sdk_client._build_client()
        cfg.assert_not_called()
        self.assertIs(out, sp.return_value)

    def test_obo_requires_host(self):
        set_user_token("viewer-token")
        with patch.object(sdk_client, "get_workspace_host", return_value=""):
            with self.assertRaises(RuntimeError):
                sdk_client._build_client()


class SpCredentialPrecedenceTest(unittest.TestCase):
    """BLOCKING #2 regression: the SP path must reproduce get_auth_headers()'s
    credential precedence — a token wins over OAuth, never the reverse."""

    def test_env_token_wins_and_short_circuits(self):
        with patch.dict("os.environ", {"DATABRICKS_TOKEN": "env-tok"}, clear=True), \
             patch.object(sdk_client, "get_workspace_host", return_value="https://h"), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "WorkspaceClient") as wsc, \
             patch.object(sdk_client, "_get_workspace_client") as cached:
            out = sdk_client._sp_client()
        cached.assert_not_called()  # injected token short-circuits before the SDK client
        self.assertEqual(cfg.call_args.kwargs["token"], "env-tok")
        self.assertEqual(cfg.call_args.kwargs["auth_type"], "pat")
        self.assertIs(out, wsc.return_value)

    def test_config_token_wins_over_oauth(self):
        # OAuth creds present (cached client) AND a token present → must use the
        # token, matching the old aiohttp path (which sent w.config.token before
        # ever calling authenticate()), NOT the cached OAuth client.
        cached = _fake_cached(token="cfg-tok", host="https://h")
        with patch.dict("os.environ", {}, clear=True), \
             patch.object(sdk_client, "get_workspace_host", return_value="https://h"), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "WorkspaceClient") as wsc, \
             patch.object(sdk_client, "_get_workspace_client", return_value=cached):
            out = sdk_client._sp_client()
        self.assertEqual(cfg.call_args.kwargs["token"], "cfg-tok")
        self.assertEqual(cfg.call_args.kwargs["auth_type"], "pat")
        self.assertIs(out, wsc.return_value)   # a fresh PAT client...
        self.assertIsNot(out, cached)          # ...not the cached OAuth client

    def test_oauth_only_uses_cached_client(self):
        cached = _fake_cached(token=None)
        with patch.dict("os.environ", {}, clear=True), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client", return_value=cached):
            out = sdk_client._sp_client()
        cfg.assert_not_called()  # no token anywhere → OAuth/authenticate() via cached
        self.assertIs(out, cached)


class AsyncCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_copies_context_into_worker(self):
        # The forwarded token is a contextvar; async_call must copy the context so
        # the sync callable sees it in the executor thread (OBO identity would be
        # lost otherwise).
        set_user_token("ctx-token")
        try:
            seen = await sdk_client.async_call(config.get_user_token)
        finally:
            set_user_token(None)
        self.assertEqual(seen, "ctx-token")

    async def test_returns_callable_result(self):
        self.assertEqual(await sdk_client.async_call(lambda a, b: a + b, 2, 3), 5)


class WorkspaceClientAsyncTest(unittest.IsolatedAsyncioTestCase):
    """BLOCKING #1: construction is offloaded off the loop under a hard deadline."""

    def tearDown(self):
        set_user_token(None)

    async def test_slow_discovery_fails_fast_without_blocking_loop(self):
        beats = 0

        async def heartbeat():
            nonlocal beats
            for _ in range(40):
                await asyncio.sleep(0.01)
                beats += 1

        def slow_build(force_sp=False):
            time.sleep(1.0)  # simulate a slow/hanging Config discovery probe
            return "sentinel"

        loop = asyncio.get_running_loop()
        hb = asyncio.create_task(heartbeat())
        with patch.object(sdk_client, "_build_client", slow_build), \
             patch.object(sdk_client, "CLIENT_BUILD_DEADLINE_SECONDS", 0.2):
            start = loop.time()
            with self.assertRaises(RuntimeError):
                await sdk_client.workspace_client()
            elapsed = loop.time() - start
        await hb
        # Caller freed at ~the deadline (not after the 1s build).
        self.assertLess(elapsed, 0.9)
        # The event loop kept running the heartbeat while the build was in flight
        # in a worker thread — it was never blocked.
        self.assertGreaterEqual(beats, 5)

    async def test_concurrent_viewers_are_isolated(self):
        def record_build(force_sp=False):
            return config.get_user_token()

        async def one(tok):
            set_user_token(tok)
            return await sdk_client.workspace_client()

        with patch.object(sdk_client, "_build_client", record_build):
            a, b = await asyncio.gather(one("tok-A"), one("tok-B"))
        self.assertEqual((a, b), ("tok-A", "tok-B"))

    async def test_reused_worker_does_not_leak_token_into_sp_build(self):
        def record_build(force_sp=False):
            tok = config.get_user_token()
            return tok if tok else "SP"

        with patch.object(sdk_client, "_build_client", record_build):
            set_user_token("viewer-A")
            obo = await sdk_client.workspace_client()
            set_user_token(None)
            sp = await sdk_client.workspace_client()
        self.assertEqual(obo, "viewer-A")
        self.assertEqual(sp, "SP")  # the reused worker did not retain viewer-A


class AccessibleCatalogsSDKTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        set_user_token(None)

    async def test_obo_resolves_and_records_obo_identity(self):
        start_identity_capture()
        set_user_token("viewer-token")
        cats = [
            CatalogInfo(name="open_cat", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN),
            CatalogInfo(name="iso_bound", isolation_mode=IsolationMode.ISOLATION_MODE_ISOLATED),
            CatalogInfo(name="iso_other", isolation_mode=IsolationMode.ISOLATION_MODE_ISOLATED),
            CatalogInfo(name="system", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN),
        ]
        binds = {
            "iso_bound": [WorkspaceBinding(
                workspace_id=111, binding_type=WorkspaceBindingBindingType.BINDING_TYPE_READ_WRITE)],
            "iso_other": [WorkspaceBinding(
                workspace_id=999, binding_type=WorkspaceBindingBindingType.BINDING_TYPE_READ_ONLY)],
        }
        fake = _fake_client(catalogs=cats, bindings_by_catalog=binds)
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)) as wc:
            out = await bindings.accessible_catalogs({"111"})
        names = {c["name"]: c["access"] for c in out}
        self.assertEqual(names, {"open_cat": "OPEN", "iso_bound": "READ_WRITE"})
        self.assertNotIn("system", names)   # internal excluded
        self.assertNotIn("iso_other", names)  # bound to a different workspace
        # Ambient identity: no force_sp override.
        for call in wc.await_args_list:
            self.assertNotIn("force_sp", call.kwargs)
            self.assertEqual(call.args, ())
        self.assertEqual(resolved_identity()["via"], "obo")

    async def test_sp_identity_recorded_without_token(self):
        start_identity_capture()
        set_user_token(None)
        fake = _fake_client(catalogs=[CatalogInfo(name="c1", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN)])
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            out = await bindings.accessible_catalogs({"111"})
        self.assertEqual([c["name"] for c in out], ["c1"])
        self.assertEqual(resolved_identity()["ran_as"], "service_principal")

    async def test_catalogs_list_failure_returns_none(self):
        fake = _fake_client(catalogs_error=RuntimeError("PERMISSION_DENIED"))
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            self.assertIsNone(await bindings.accessible_catalogs({"111"}))

    async def test_no_client_returns_none(self):
        with patch.object(bindings, "workspace_client", AsyncMock(side_effect=RuntimeError("no host"))):
            self.assertIsNone(await bindings.accessible_catalogs({"111"}))

    async def test_per_catalog_binding_failure_is_swallowed(self):
        # iso_bad's bindings read raises; it must be omitted (empty bindings), while
        # the rest of resolution still succeeds — the documented degradation.
        cats = [
            CatalogInfo(name="iso_good", isolation_mode=IsolationMode.ISOLATION_MODE_ISOLATED),
            CatalogInfo(name="iso_bad", isolation_mode=IsolationMode.ISOLATION_MODE_ISOLATED),
        ]
        binds = {"iso_good": [WorkspaceBinding(
            workspace_id=111, binding_type=WorkspaceBindingBindingType.BINDING_TYPE_READ_WRITE)]}
        fake = _fake_client(catalogs=cats, bindings_by_catalog=binds, bindings_errors={"iso_bad"})
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            out = await bindings.accessible_catalogs({"111"})
        names = {c["name"] for c in out}
        self.assertEqual(names, {"iso_good"})

    async def test_empty_catalogs_returns_empty_list(self):
        fake = _fake_client(catalogs=[])
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            self.assertEqual(await bindings.accessible_catalogs({"111"}), [])


class AllCatalogsSDKTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        set_user_token(None)

    async def test_lists_all_with_normalized_isolation(self):
        start_identity_capture()
        set_user_token(None)
        cats = [
            CatalogInfo(name="a", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN),
            CatalogInfo(name="b", isolation_mode=IsolationMode.ISOLATION_MODE_ISOLATED),
            CatalogInfo(name="system", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN),  # excluded
            CatalogInfo(name="c", isolation_mode=None),  # defaults to OPEN
        ]
        fake = _fake_client(catalogs=cats)
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            out = await bindings.all_catalogs()
        self.assertEqual(
            out,
            [
                {"name": "a", "access": "ALL", "isolation": "OPEN"},
                {"name": "b", "access": "ALL", "isolation": "ISOLATED"},
                {"name": "c", "access": "ALL", "isolation": "OPEN"},
            ],
        )
        self.assertEqual(resolved_identity()["ran_as"], "service_principal")

    async def test_failure_returns_none(self):
        fake = _fake_client(catalogs_error=RuntimeError("boom"))
        with patch.object(bindings, "workspace_client", AsyncMock(return_value=fake)):
            self.assertIsNone(await bindings.all_catalogs())


if __name__ == "__main__":
    unittest.main()

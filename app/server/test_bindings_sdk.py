"""Tests for the SDK-backed Unity Catalog binding resolution (issue #60, phase 1).

These prove the transport migration preserves the app's identity model exactly:

* ``workspace_client`` selects the SAME identity ``get_auth_headers`` would — the
  forwarded viewer token (OBO) when present, the app service principal otherwise,
  and the SP under the ``FORCE_SP`` deploy knob.
* ``accessible_catalogs`` / ``all_catalogs`` run as that ambient identity (no
  ``force_sp``, no SP retry) and record it via ``record_rest_identity``.
* Failures degrade gracefully: the catalogs read failing returns ``None`` (caller
  falls back to SQL enumeration); a single catalog's bindings read failing is
  swallowed (that catalog is omitted) without failing the whole resolution.
* ``async_call`` bridges a sync SDK call onto the executor with the request's
  contextvars copied, so OBO/phase state stays visible in the worker thread.
"""

import unittest
from unittest.mock import MagicMock, patch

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


class WorkspaceClientIdentityTest(unittest.TestCase):
    def tearDown(self):
        set_user_token(None)

    def test_obo_builds_viewer_token_client(self):
        set_user_token("viewer-token")
        with patch.object(sdk_client, "get_workspace_host", return_value="https://ws"), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "WorkspaceClient") as wsc, \
             patch.object(sdk_client, "_get_workspace_client") as sp:
            out = sdk_client.workspace_client()
        sp.assert_not_called()  # OBO, not the SP client
        _, kwargs = cfg.call_args
        self.assertEqual(kwargs["token"], "viewer-token")
        self.assertEqual(kwargs["auth_type"], "pat")
        self.assertEqual(kwargs["host"], "https://ws")
        self.assertIs(out, wsc.return_value)

    def test_force_sp_uses_sp_client_even_with_token(self):
        set_user_token("viewer-token")
        with patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client") as sp:
            out = sdk_client.workspace_client(force_sp=True)
        cfg.assert_not_called()  # no per-request OBO client built
        self.assertIs(out, sp.return_value)

    def test_no_token_uses_sp_client(self):
        set_user_token(None)
        with patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client") as sp:
            out = sdk_client.workspace_client()
        cfg.assert_not_called()
        self.assertIs(out, sp.return_value)

    def test_force_sp_env_knob_forces_sp(self):
        # FORCE_SP makes get_user_token() return None app-wide, so even a forwarded
        # token resolves to the SP — SP-only mode honored exactly as for REST.
        set_user_token("viewer-token")
        with patch.object(config, "FORCE_SP", True), \
             patch.object(sdk_client, "Config") as cfg, \
             patch.object(sdk_client, "_get_workspace_client") as sp:
            out = sdk_client.workspace_client()
        cfg.assert_not_called()
        self.assertIs(out, sp.return_value)

    def test_obo_requires_host(self):
        set_user_token("viewer-token")
        with patch.object(sdk_client, "get_workspace_host", return_value=""):
            with self.assertRaises(RuntimeError):
                sdk_client.workspace_client()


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
        with patch.object(bindings, "workspace_client", return_value=fake) as wc:
            out = await bindings.accessible_catalogs({"111"})
        names = {c["name"]: c["access"] for c in out}
        self.assertEqual(names, {"open_cat": "OPEN", "iso_bound": "READ_WRITE"})
        self.assertNotIn("system", names)   # internal excluded
        self.assertNotIn("iso_other", names)  # bound to a different workspace
        # Ambient identity: no force_sp override anywhere.
        for call in wc.call_args_list:
            self.assertNotIn("force_sp", call.kwargs)
            self.assertEqual(call.args, ())
        self.assertEqual(resolved_identity()["via"], "obo")

    async def test_sp_identity_recorded_without_token(self):
        start_identity_capture()
        set_user_token(None)
        fake = _fake_client(catalogs=[CatalogInfo(name="c1", isolation_mode=IsolationMode.ISOLATION_MODE_OPEN)])
        with patch.object(bindings, "workspace_client", return_value=fake):
            out = await bindings.accessible_catalogs({"111"})
        self.assertEqual([c["name"] for c in out], ["c1"])
        self.assertEqual(resolved_identity()["ran_as"], "service_principal")

    async def test_catalogs_list_failure_returns_none(self):
        fake = _fake_client(catalogs_error=RuntimeError("PERMISSION_DENIED"))
        with patch.object(bindings, "workspace_client", return_value=fake):
            self.assertIsNone(await bindings.accessible_catalogs({"111"}))

    async def test_no_client_returns_none(self):
        with patch.object(bindings, "workspace_client", side_effect=RuntimeError("no host")):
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
        with patch.object(bindings, "workspace_client", return_value=fake):
            out = await bindings.accessible_catalogs({"111"})
        names = {c["name"] for c in out}
        self.assertEqual(names, {"iso_good"})

    async def test_empty_catalogs_returns_empty_list(self):
        fake = _fake_client(catalogs=[])
        with patch.object(bindings, "workspace_client", return_value=fake):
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
        with patch.object(bindings, "workspace_client", return_value=fake):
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
        with patch.object(bindings, "workspace_client", return_value=fake):
            self.assertIsNone(await bindings.all_catalogs())


if __name__ == "__main__":
    unittest.main()

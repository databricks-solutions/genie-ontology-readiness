import contextvars
import unittest
from unittest.mock import AsyncMock, patch

from server import behavior_flags, config, sql_client
from server.routes import workspaces as ws_route


class RestIdentityAttributionTest(unittest.TestCase):
    """record_rest_identity() must attribute a successful REST read to the identity
    actually used, keyed off the EFFECTIVE force_sp (the per-request override layered
    over the deploy-time FORCE_SP knob), not the raw module constant (#190)."""

    def _resolve(self, *, deploy_force_sp, override, token):
        """Run record_rest_identity under the given state in an isolated context and
        return (recorded_mode, resolved_identity())."""
        def _run():
            # Both record_rest_identity and get_user_token resolve the deploy default
            # live through effective_config → config.FORCE_SP (no admin override in test).
            with patch.object(config, "FORCE_SP", deploy_force_sp):
                behavior_flags.set_behavior_overrides(force_sp=override)
                config.set_user_token(token)
                sql_client.start_identity_capture()
                sql_client.record_rest_identity()
                return sql_client._identity_recorder.get()[0], sql_client.resolved_identity()
        return contextvars.copy_context().run(_run)

    def test_false_override_over_forced_env_deploy_attributes_obo(self):
        # B1 regression: deployed FORCE_SP=True but the request overrides force_sp=False,
        # so OBO is re-enabled for this call and the REST read succeeds as the viewer.
        # The recorded/resolved identity must reflect the OBO credential, NOT sp_forced_env.
        mode, resolved = self._resolve(deploy_force_sp=True, override=False, token="viewer-tok")
        self.assertEqual(mode, "obo")
        self.assertNotEqual(mode, "sp_forced_env")
        self.assertEqual(resolved["via"], "obo")
        self.assertEqual(resolved["ran_as"], "user")

    def test_forced_env_deploy_without_override_still_sp_forced_env(self):
        # No per-request override: the deploy-time FORCE_SP knob drives SP-only mode.
        mode, resolved = self._resolve(deploy_force_sp=True, override=None, token="viewer-tok")
        self.assertEqual(mode, "sp_forced_env")
        self.assertEqual(resolved["via"], "sp_forced_env")

    def test_true_override_over_obo_deploy_is_sp_forced_call(self):
        # A per-request force_sp=True over a deployed FORCE_SP=False forces the SP for
        # this call only — labelled sp_forced_call (the call forced it, not the deploy).
        mode, resolved = self._resolve(deploy_force_sp=False, override=True, token="viewer-tok")
        self.assertEqual(mode, "sp_forced_call")
        self.assertEqual(resolved["via"], "sp_only")

    def test_obo_default_when_token_present_and_no_force(self):
        mode, _ = self._resolve(deploy_force_sp=False, override=None, token="viewer-tok")
        self.assertEqual(mode, "obo")

    def test_sp_no_token_when_no_viewer_token(self):
        mode, _ = self._resolve(deploy_force_sp=False, override=None, token=None)
        self.assertEqual(mode, "sp_no_token")


class QueryCaptureTest(unittest.TestCase):
    def test_capture_records_normalized_sql_and_params(self):
        sql_client.start_query_capture()
        sql_client.record_query("SELECT  1\n   FROM   t", {"a": 5})
        sql_client.record_query("SELECT 2")
        caps = sql_client.captured_queries()
        self.assertEqual(len(caps), 2)
        self.assertEqual(caps[0]["sql"], "SELECT 1 FROM t")  # whitespace collapsed
        self.assertEqual(caps[0]["parameters"], {"a": "5"})
        self.assertNotIn("parameters", caps[1])

    def test_capture_dedups_identical_statements(self):
        # The drill-down "View SQL" disclosure should show each distinct query once,
        # not one row per identical repeated statement (per-batch scans, etc.).
        # Run in a copied context so start_query_capture() doesn't leak into other tests.
        import contextvars

        def _run():
            sql_client.start_query_capture()
            sql_client.record_query("SELECT 1 FROM t", {"a": 1})
            sql_client.record_query("SELECT 1 FROM t", {"a": 1})  # exact dup
            sql_client.record_query("SELECT 1 FROM t", {"a": 2})  # same sql, different param
            sql_client.record_query("SELECT 2 FROM u")
            return sql_client.captured_queries()

        caps = contextvars.copy_context().run(_run)
        self.assertEqual(len(caps), 3)  # the exact dup collapsed; the rest kept
        self.assertEqual(caps[0]["sql"], "SELECT 1 FROM t")

    def test_capture_noop_without_start(self):
        # Fresh context with no start_query_capture → recording is a no-op, not an error.
        import contextvars

        def _run():
            sql_client.record_query("SELECT 1")
            return sql_client.captured_queries()

        self.assertEqual(contextvars.copy_context().run(_run), [])


class WorkspacesRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_lists_workspaces_and_marks_current(self):
        rows = [
            {"workspace_id": "111", "workspace_name": "alpha", "workspace_url": "u1", "status": "RUNNING"},
            {"workspace_id": "222", "workspace_name": "beta", "workspace_url": "u2", "status": "RUNNING"},
        ]
        execute = AsyncMock(return_value=rows)
        with patch.object(ws_route, "execute_sql", execute), patch.object(ws_route, "WORKSPACE_ID", "222"):
            resp = await ws_route.list_workspaces(x_forwarded_access_token=None)
        self.assertTrue(resp["available"])
        self.assertEqual(len(resp["workspaces"]), 2)
        current = [w for w in resp["workspaces"] if w["is_current"]]
        self.assertEqual([w["id"] for w in current], ["222"])

    async def test_falls_back_to_current_workspace_on_read_failure(self):
        execute = AsyncMock(side_effect=Exception("no SELECT on system.access"))
        with patch.object(ws_route, "execute_sql", execute), patch.object(ws_route, "WORKSPACE_ID", "999"):
            resp = await ws_route.list_workspaces(x_forwarded_access_token=None)
        self.assertFalse(resp["available"])
        self.assertEqual([w["id"] for w in resp["workspaces"]], ["999"])


if __name__ == "__main__":
    unittest.main()

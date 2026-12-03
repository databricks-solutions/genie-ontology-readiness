import datetime
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes
from server.workspace_filter import set_workspace_filter

# A fixed app workspace id so "unset → own workspace" is deterministic regardless of
# the ambient DATABRICKS_WORKSPACE_ID env (which drives config.WORKSPACE_ID at import
# and was the source of the order/environment-dependent flake in this suite).
_APP_WS = "900"


def _counts_row(total=3, active=2, users=5, questions=40, dashboard=1, last_active_date=None):
    return [{"total": str(total), "active_30d": str(active), "distinct_users_30d": str(users),
             "questions_30d": str(questions), "dashboard_embedded": str(dashboard),
             "last_active_date": last_active_date}]


class GenieAuditCountsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Pin the app workspace id and start from a known-unset filter so every test
        # here is hermetic — passes alone and in the suite, in any order.
        self._ws = patch("server.config.WORKSPACE_ID", _APP_WS)
        self._ws.start()
        set_workspace_filter(None)

    def tearDown(self):
        set_workspace_filter(None)  # don't leak filter state across tests
        self._ws.stop()

    async def test_scopes_audit_scan_to_selected_workspaces_and_lookback(self):
        execute = AsyncMock(return_value=_counts_row(total=3, active=2, users=5, questions=40, dashboard=1))
        set_workspace_filter({"mode": "include", "workspace_ids": ["111"]})

        with patch.object(probes, "execute_sql", execute):
            result = await probes._genie_audit_counts()

        # Full graded-usage shape, with the derived recency (no last_active_date → None).
        self.assertEqual(result, {"total": 3, "active_30d": 2, "questions_30d": 40,
                                  "distinct_users_30d": 5, "dashboard_embedded": 1,
                                  "last_active_date": None, "recency_days": None})
        query = execute.await_args.args[0]
        # The single source scan applies the workspace predicate once.
        self.assertEqual(query.count("CAST(workspace_id AS STRING) IN (:wsf_0)"), 1)
        from server.signal_spec import GENIE_ACTIVE_WINDOW_DAYS, GENIE_AUDIT_LOOKBACK_DAYS, GENIE_NAME_LOOKBACK_DAYS
        self.assertEqual((GENIE_AUDIT_LOOKBACK_DAYS, GENIE_ACTIVE_WINDOW_DAYS, GENIE_NAME_LOOKBACK_DAYS), (30, 30, 90))
        self.assertIn("event_date >= current_date() - INTERVAL 30 DAYS", query)
        self.assertNotIn("INTERVAL 90 DAYS", query)
        self.assertEqual(query.count("FROM system.access.audit"), 1)
        self.assertIn("dashboard_embedded = 1", query)
        self.assertEqual(execute.await_args.kwargs["parameters"], {"wsf_0": "111"})

    async def test_derives_recency_days_from_last_active_date(self):
        three_days_ago = (datetime.date.today() - datetime.timedelta(days=3)).isoformat()
        execute = AsyncMock(return_value=_counts_row(last_active_date=three_days_ago))

        with patch.object(probes, "execute_sql", execute):
            result = await probes._genie_audit_counts()

        self.assertEqual(result["last_active_date"], three_days_ago)
        self.assertEqual(result["recency_days"], 3)

    async def test_exclude_mode_uses_not_in(self):
        execute = AsyncMock(return_value=_counts_row(total=1, active=0))
        set_workspace_filter({"mode": "exclude", "workspace_ids": ["111", "222"]})

        with patch.object(probes, "execute_sql", execute):
            await probes._genie_audit_counts()

        query = execute.await_args.args[0]
        self.assertIn("CAST(workspace_id AS STRING) NOT IN (:wsf_0, :wsf_1)", query)
        self.assertEqual(execute.await_args.kwargs["parameters"], {"wsf_0": "111", "wsf_1": "222"})

    async def test_unset_filter_scopes_to_the_app_workspace(self):
        # Post-#176: an UNSET filter defaults to THIS app's own workspace, never
        # account-wide. The predicate carries the app workspace id (one scan).
        execute = AsyncMock(return_value=_counts_row(total=0, active=0))
        set_workspace_filter(None)

        with patch.object(probes, "execute_sql", execute):
            await probes._genie_audit_counts()

        query = execute.await_args.args[0]
        self.assertEqual(query.count("CAST(workspace_id AS STRING) IN (:wsf_0)"), 1)
        self.assertEqual(execute.await_args.kwargs["parameters"], {"wsf_0": _APP_WS})

    async def test_omits_workspace_predicate_only_for_explicit_all(self):
        # Only an EXPLICIT all-workspaces choice scans the whole account (no predicate,
        # no parameters). A merely-unset filter must not reach this state.
        execute = AsyncMock(return_value=_counts_row(total=0, active=0))
        set_workspace_filter({"mode": "all"})

        with patch.object(probes, "execute_sql", execute):
            await probes._genie_audit_counts()

        self.assertNotIn("wsf_", execute.await_args.args[0])
        self.assertIsNone(execute.await_args.kwargs["parameters"])

    async def test_degrades_gracefully_when_audit_query_fails(self):
        execute = AsyncMock(side_effect=TimeoutError("audit query timed out"))

        with patch.object(probes, "execute_sql", execute):
            result = await probes._genie_audit_counts()

        self.assertEqual(result, {"total": None, "active_30d": None})


class GenieAuditRowsTest(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        set_workspace_filter(None)

    async def test_resolves_display_name_classifies_type_and_keeps_space_id(self):
        # The query COALESCEs the resolved name over the id; a space with no name in
        # the window falls back to its id (the row's `agent` == `space_id`). Each row
        # carries its agent type and 30-day conversation usage.
        set_workspace_filter({"mode": "include", "workspace_ids": ["222"]})  # single ws
        execute = AsyncMock(return_value=[
            {"agent": "Portfolio Assistant", "space_id": "01f1a", "events": "1158",
             "questions": "42", "users": "7", "active_30d": 1, "dashboard_embedded": 0},
            {"agent": "01f1b", "space_id": "01f1b", "events": "5",
             "questions": "0", "users": "0", "active_30d": 0, "dashboard_embedded": 1},
        ])
        with patch.object(probes, "execute_sql", execute):
            rows = await probes._genie_audit_rows()

        query = execute.await_args.args[0]
        self.assertIn("max_by(request_params.display_name, event_time)", query)
        self.assertIn("COALESCE(nm.space_name, a.space_id) AS agent", query)
        self.assertIn("request_params.space_id <> 'new'", query)  # drop the placeholder
        self.assertIn("dashboard_refs", query)  # classification source
        self.assertEqual(rows[0], {"agent": "Portfolio Assistant", "space_id": "01f1a",
                                   "type": "Standalone", "questions": 42, "users": 7,
                                   "events": 1158, "active_30d": "Yes"})
        self.assertEqual(rows[1]["agent"], rows[1]["space_id"])    # fallback to id
        self.assertEqual(rows[1]["type"], "Dashboard-embedded")    # seen in a dashboard-genie response

    async def test_scopes_name_window_to_selected_workspaces(self):
        set_workspace_filter({"mode": "include", "workspace_ids": ["222"]})
        execute = AsyncMock(return_value=[])
        with patch.object(probes, "execute_sql", execute):
            await probes._genie_audit_rows()

        query = execute.await_args.args[0]
        # The workspace predicate is applied to the names CTE, the dashboard-refs CTE,
        # and the activity scan.
        self.assertEqual(query.count("CAST(workspace_id AS STRING) IN (:wsf_0)"), 3)
        self.assertEqual(execute.await_args.kwargs["parameters"], {"wsf_0": "222"})


def _drill_row(agent, space_id, **over):
    row = {"agent": agent, "space_id": space_id, "events": "1",
           "questions": "0", "users": "0", "active_30d": 0, "dashboard_embedded": 0}
    row.update(over)
    return row


class GenieNameRestEnrichmentTest(unittest.IsolatedAsyncioTestCase):
    """#29: resolve Genie Space names for spaces only *queried* in the audit window
    (no create/update event, so no display_name), without widening the data scope."""

    def tearDown(self):
        set_workspace_filter(None)

    async def test_name_in_window_resolves_without_rest(self):
        # In-window create/update → name from the audit log; REST path is never used.
        execute = AsyncMock(return_value=[_drill_row("Sales Assistant", "01f1aaaa")])
        resolver = AsyncMock(return_value={})
        with patch.object(probes, "execute_sql", execute), \
             patch.object(probes, "_resolve_genie_names_rest", resolver):
            rows = await probes._genie_audit_rows()
        resolver.assert_not_awaited()
        self.assertEqual(rows[0]["agent"], "Sales Assistant")
        self.assertEqual(rows[0]["space_id"], "01f1aaaa")

    async def test_name_outside_window_is_deferred(self):
        # Only queried in the window (agent == space_id): keep the id until
        # deferred enrichment resolves the title; audit reads never call REST.
        execute = AsyncMock(return_value=[_drill_row("01f1bbbb", "01f1bbbb")])
        resolver = AsyncMock(return_value={"01f1bbbb": "Finance Explorer"})
        with patch.object(probes, "execute_sql", execute), \
             patch.object(probes, "_resolve_genie_names_rest", resolver):
            rows = await probes._genie_audit_rows()
        resolver.assert_not_awaited()
        self.assertEqual(rows[0]["agent"], "01f1bbbb")
        self.assertEqual(rows[0]["space_id"], "01f1bbbb")

    async def test_unresolved_name_degrades_to_space_id(self):
        # In-window names stay intact and unresolved names keep their space id.
        # REST resolution is deferred for every row, including unresolved ones.
        execute = AsyncMock(return_value=[
            _drill_row("Resolved One", "01f1cccc", active_30d=1),
            _drill_row("01f1dddd", "01f1dddd"),
        ])
        resolver = AsyncMock(return_value={})  # nothing resolved
        with patch.object(probes, "execute_sql", execute), \
             patch.object(probes, "_resolve_genie_names_rest", resolver):
            rows = await probes._genie_audit_rows()
        resolver.assert_not_awaited()
        self.assertEqual(rows[0]["agent"], "Resolved One")
        self.assertEqual(rows[1]["agent"], rows[1]["space_id"])

    async def test_rest_failure_keeps_audit_rows(self):
        # A raising REST path must never drop the audit-derived rows.
        execute = AsyncMock(return_value=[_drill_row("01f1eeee", "01f1eeee")])
        resolver = AsyncMock(side_effect=RuntimeError("genie REST down"))
        with patch.object(probes, "execute_sql", execute), \
             patch.object(probes, "_resolve_genie_names_rest", resolver):
            rows = await probes._genie_audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["agent"], rows[0]["space_id"])


class ResolveGenieNamesRestTest(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_titles_sp_only_and_skips_non_hex(self):
        titles = {"01f1aaaa": "Sales", "01f1bbbb": None}
        title = AsyncMock(side_effect=lambda host, headers, sid: titles.get(sid))
        with patch.object(probes, "get_workspace_host", return_value="https://ws"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer sp"}) as gah, \
             patch.object(probes, "_genie_space_title", title):
            out = await probes._resolve_genie_names_rest(["01f1aaaa", "01f1bbbb", "new", ""])
        self.assertEqual(out, {"01f1aaaa": "Sales"})       # only the one with a title
        gah.assert_called_once_with(force_sp=True)          # SP-only, never OBO
        looked_up = {c.args[2] for c in title.await_args_list}
        self.assertEqual(looked_up, {"01f1aaaa", "01f1bbbb"})  # 'new' / '' are not hex-shaped

    async def test_caps_the_number_of_lookups(self):
        ids = [f"01f1{i:04x}" for i in range(probes._GENIE_NAME_REST_MAX + 10)]
        title = AsyncMock(return_value="x")
        with patch.object(probes, "get_workspace_host", return_value="https://ws"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer sp"}), \
             patch.object(probes, "_genie_space_title", title):
            await probes._resolve_genie_names_rest(ids)
        self.assertEqual(title.await_count, probes._GENIE_NAME_REST_MAX)

    async def test_degrades_when_no_host_or_headers(self):
        title = AsyncMock(return_value="x")
        with patch.object(probes, "get_workspace_host", return_value=""), \
             patch.object(probes, "get_auth_headers", return_value=None), \
             patch.object(probes, "_genie_space_title", title):
            out = await probes._resolve_genie_names_rest(["01f1aaaa"])
        self.assertEqual(out, {})
        title.assert_not_awaited()

    async def test_empty_input_makes_no_calls(self):
        title = AsyncMock()
        with patch.object(probes, "_genie_space_title", title):
            out = await probes._resolve_genie_names_rest([])
        self.assertEqual(out, {})
        title.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

"""MCP JSON-RPC interface over the assessment API (#191).

Drives the ``/api/mcp`` JSON-RPC surface through an httpx ``ASGITransport`` TestClient
(the same style as ``assessment/test_assessment_api.py``), with the warehouse/Lakebase
seams patched so the suite is hermetic. Covers:

* ``initialize`` + ``tools/list`` discovery (every wrapped verb is advertised);
* a full configure_and_run flow (start → status → result) and the blocking variant;
* a single-pillar run;
* status + result read-back consistency with the REST HTTP API (byte-for-byte);
* ``pillar_key`` validation rejection;
* identity: tools resolve ownership via the SAME ``current_principal`` path the REST
  routes use, so a different principal cannot read another's run (no escalation).
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI

from server.assessment import runs, scoring
from server.routes import _shared
from server.routes import assess as assess_routes
from server.routes import mcp as mcp_routes


def _complete_stream(overall=None, pillars=None, top_gaps=None):
    """A fake ``run_assessment_stream`` that finishes immediately with a scorecard."""
    ov = overall or {"score": 42.0, "level": 2, "level_label": "Developing"}
    pil = pillars or [{"key": "metadata", "name": "Metadata Richness", "score": 50.0,
                       "available": True, "signals": [], "gaps": []}]
    tg = top_gaps or []

    async def _stream():
        yield {"type": "pillar", "pillar": pil[0]}
        yield {"type": "complete", "overall": ov, "pillars": pil, "top_gaps": tg}

    return _stream


class _McpBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.principal = "a@x"
        app = FastAPI()
        # Mount BOTH routers under /api: the MCP tools call the assess handlers directly
        # (in-process), and the consistency test also drives the REST endpoints over HTTP.
        app.include_router(mcp_routes.router, prefix="/api")
        app.include_router(assess_routes.router, prefix="/api")
        app.dependency_overrides[_shared.current_principal] = lambda: self.principal
        self.app = app
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        self._patches = [
            patch.object(runs.snapshots, "saves_history", AsyncMock(return_value=False)),
            patch.object(runs.snapshots, "save_snapshot", AsyncMock(return_value=None)),
        ]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        await self.client.aclose()
        for p in self._patches:
            p.stop()
        for r in list(runs._runs.values()):
            if r.task and not r.task.done():
                r.task.cancel()
        runs._runs.clear()

    async def _rpc(self, method, params=None, msg_id=1, headers=None):
        body = {"jsonrpc": "2.0", "method": method}
        if msg_id is not None:
            body["id"] = msg_id
        if params is not None:
            body["params"] = params
        return await self.client.post("/api/mcp", json=body, headers=headers)

    async def _call_tool(self, name, arguments=None, msg_id=1, headers=None):
        """Invoke a tool and return (structuredContent, is_error)."""
        resp = await self._rpc("tools/call", {"name": name, "arguments": arguments or {}},
                               msg_id, headers=headers)
        self.assertEqual(resp.status_code, 200)
        envelope = resp.json()
        self.assertEqual(envelope["jsonrpc"], "2.0")
        self.assertNotIn("error", envelope)
        result = envelope["result"]
        return result["structuredContent"], result["isError"]

    async def _await_run(self, run_id):
        task = runs._runs[run_id].task
        if task:
            await task


class DiscoveryTest(_McpBase):
    async def test_initialize_reports_protocol_and_server_info(self):
        resp = await self._rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(resp.status_code, 200)
        result = resp.json()["result"]
        self.assertEqual(result["protocolVersion"], mcp_routes.MCP_PROTOCOL_VERSION)
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "genie-ontology-readiness")
        self.assertIn("instructions", result)

    async def test_tools_list_advertises_every_wrapped_verb(self):
        resp = await self._rpc("tools/list")
        self.assertEqual(resp.status_code, 200)
        tools = resp.json()["result"]["tools"]
        names = {t["name"] for t in tools}
        expected = {
            "configure_and_run_assessment", "run_assessment_and_wait", "run_pillar",
            "get_run_status", "get_run_result", "cancel_run",
            "list_snapshots", "get_snapshot", "compare_snapshots",
        }
        self.assertEqual(names, expected)
        # Every tool is self-describing: a description and an object input schema.
        for t in tools:
            self.assertTrue(t["description"])
            self.assertEqual(t["inputSchema"]["type"], "object")
        # run_pillar advertises the canonical pillar keys for discovery.
        run_pillar = next(t for t in tools if t["name"] == "run_pillar")
        self.assertEqual(
            run_pillar["inputSchema"]["properties"]["pillar_key"]["enum"],
            list(scoring.PILLARS_BY_KEY.keys()),
        )

    async def test_unknown_method_and_tool_are_rejected(self):
        resp = await self._rpc("does/not/exist")
        self.assertEqual(resp.json()["error"]["code"], -32601)

        resp = await self._rpc("tools/call", {"name": "nope", "arguments": {}})
        err = resp.json()["error"]
        self.assertEqual(err["code"], -32602)
        self.assertIn("nope", err["message"])

    async def test_notification_gets_202_and_no_body(self):
        # No `id` → a notification; the server acknowledges with 202 and no JSON-RPC body.
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.content, b"")


class FullFlowTest(_McpBase):
    async def test_configure_run_status_result_flow(self):
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            started, is_error = await self._call_tool(
                "configure_and_run_assessment", {"catalogs": ["c1"]})
            self.assertFalse(is_error)
            run_id = started["run_id"]
            await self._await_run(run_id)

            status, is_error = await self._call_tool("get_run_status", {"run_id": run_id})
            self.assertFalse(is_error)
            self.assertEqual(status["state"], "finished")
            self.assertEqual(status["scope"]["catalogs"], ["c1"])

            result, is_error = await self._call_tool("get_run_result", {"run_id": run_id})
            self.assertFalse(is_error)
            self.assertEqual(result["overall"]["score"], 42.0)
            self.assertEqual(result["pillars"][0]["key"], "metadata")
            self.assertEqual(result["scope"]["catalogs"], ["c1"])

    async def test_run_and_wait_returns_scorecard_in_one_call(self):
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            result, is_error = await self._call_tool(
                "run_assessment_and_wait", {"catalogs": ["c1"], "wait": 5})
        self.assertFalse(is_error)
        self.assertEqual(result["overall"]["score"], 42.0)
        self.assertEqual(result["pillars"][0]["key"], "metadata")

    async def test_result_and_status_match_the_rest_http_api(self):
        """The MCP tool result is byte-for-byte what the REST endpoint returns — the MCP
        surface is a thin wrapper over the same in-process handlers, no parallel path."""
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            started, _ = await self._call_tool("configure_and_run_assessment", {"catalogs": ["c1"]})
            run_id = started["run_id"]
            await self._await_run(run_id)

            mcp_status, _ = await self._call_tool("get_run_status", {"run_id": run_id})
            http_status = (await self.client.get(f"/api/assess/runs/{run_id}")).json()
            self.assertEqual(mcp_status, http_status)

            mcp_result, _ = await self._call_tool("get_run_result", {"run_id": run_id})
            http_result = (await self.client.get(f"/api/assess/runs/{run_id}/result")).json()
            self.assertEqual(mcp_result, http_result)


class SinglePillarTest(_McpBase):
    async def test_run_pillar_returns_isolated_scorecard_entry(self):
        pillar = {"key": "metadata", "name": "Metadata Richness", "score": 65.0, "level": 3,
                  "available": True, "signals": [{"label": "Tables", "value": 10}],
                  "gaps": ["Add comments"], "metrics": {"tables": 10}, "identity": {},
                  "source_queries": []}
        with patch.object(assess_routes, "run_single_pillar", AsyncMock(return_value=pillar)) as m:
            body, is_error = await self._call_tool(
                "run_pillar", {"pillar_key": "metadata", "catalogs": ["c1"]})
        self.assertFalse(is_error)
        self.assertEqual(body["key"], "metadata")
        self.assertEqual(body["score"], 65.0)
        # The real single-pillar path was called with the metadata key + scope.
        self.assertEqual(m.call_args.args[0], "metadata")
        self.assertEqual(m.call_args.kwargs["catalogs"], ["c1"])

    async def test_invalid_pillar_key_is_rejected_by_schema_enum(self):
        # The run_pillar inputSchema advertises an enum built from the authoritative
        # PILLAR_KEYS, and that enum is enforced before the handler runs.
        with patch.object(assess_routes, "run_single_pillar", AsyncMock()) as m:
            body, is_error = await self._call_tool("run_pillar", {"pillar_key": "not_a_pillar"})
        self.assertTrue(is_error)
        self.assertIn("allowed values", body["error"])
        self.assertIn("uc_foundation", body["allowed_values"])
        m.assert_not_called()  # a bad key never reaches the assessment handler

    async def test_missing_pillar_key_is_rejected(self):
        with patch.object(assess_routes, "run_single_pillar", AsyncMock()) as m:
            body, is_error = await self._call_tool("run_pillar", {})
        self.assertTrue(is_error)
        self.assertIn("pillar_key", body["error"])
        m.assert_not_called()


class IdentityTest(_McpBase):
    _TOKEN = "obo-token-abc"

    async def test_obo_token_is_forwarded_into_the_full_run_handler(self):
        """The forwarded X-Forwarded-Access-Token rides the JSON-RPC HTTP request and is
        passed verbatim into the run registry — the MCP surface runs OBO as the viewer,
        never with its own identity."""
        fake_run = SimpleNamespace(id="rid-1")
        # saves_history is already stubbed False by _McpBase; start_run is replaced so the
        # token it receives can be asserted without launching a real background task.
        with patch.object(runs, "start_run", MagicMock(return_value=fake_run)) as m:
            started, is_error = await self._call_tool(
                "configure_and_run_assessment", {"catalogs": ["c1"]},
                headers={"X-Forwarded-Access-Token": self._TOKEN})
        self.assertFalse(is_error)
        self.assertEqual(started["run_id"], "rid-1")
        # runs.start_run(principal, user_token, wsf, catalogs, schemas, ...) — the token is arg[1].
        self.assertEqual(m.call_args.args[1], self._TOKEN)

    async def test_obo_token_is_forwarded_into_the_single_pillar_handler(self):
        pillar = {"key": "metadata", "available": True, "score": 1.0}
        with patch.object(assess_routes, "run_single_pillar",
                          AsyncMock(return_value=pillar)) as m:
            _, is_error = await self._call_tool(
                "run_pillar", {"pillar_key": "metadata"},
                headers={"X-Forwarded-Access-Token": self._TOKEN})
        self.assertFalse(is_error)
        self.assertEqual(m.call_args.kwargs["user_token"], self._TOKEN)

    async def test_ownership_enforced_on_run_result(self):
        """A run's result is readable only by the identity that started it."""
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            started, _ = await self._call_tool("configure_and_run_assessment", {})
            run_id = started["run_id"]
            await self._await_run(run_id)

            # Owner reads the result.
            result, is_error = await self._call_tool("get_run_result", {"run_id": run_id})
            self.assertFalse(is_error)
            self.assertEqual(result["run_id"], run_id)

            # A different identity cannot read it.
            self.app.dependency_overrides[_shared.current_principal] = lambda: "other@x"
            result, is_error = await self._call_tool("get_run_result", {"run_id": run_id})
            self.assertTrue(is_error)
            self.assertIn("no longer available", result["error"])

    async def test_ownership_enforced_on_cancel_of_an_active_run(self):
        """A different identity cannot cancel an owner's ACTIVE run; the owner can. (Uses a
        gated stream so the run is genuinely still running when the cancels are attempted.)"""
        gate = asyncio.Event()

        def gated_stream():
            async def _stream():
                await gate.wait()
                yield {"type": "complete", "overall": {}, "pillars": [], "top_gaps": []}
            return _stream

        with patch.object(runs, "run_assessment_stream", gated_stream()):
            started, _ = await self._call_tool("configure_and_run_assessment", {})
            run_id = started["run_id"]
            # The run is active (the stream is blocked on the gate).
            self.assertFalse(runs._runs[run_id].done)

            # A different identity cannot cancel it, and it keeps running.
            self.app.dependency_overrides[_shared.current_principal] = lambda: "other@x"
            body, is_error = await self._call_tool("cancel_run", {"run_id": run_id})
            self.assertTrue(is_error)
            self.assertIn("no longer running", body["error"])
            self.assertFalse(runs._runs[run_id].done)

            # The owner can cancel it.
            self.app.dependency_overrides[_shared.current_principal] = lambda: self.principal
            body, is_error = await self._call_tool("cancel_run", {"run_id": run_id})
            self.assertFalse(is_error)
            self.assertTrue(body["cancelled"])

        gate.set()

    async def test_ownership_enforced_on_snapshot_and_compare(self):
        """get_snapshot / compare_snapshots pass the resolved principal as created_by, so a
        snapshot that isn't the caller's is simply not found."""
        owner = self.principal

        async def _fake_get(snapshot_id, created_by=None):
            # Only the owner can see the snapshots.
            if created_by == owner:
                return {"id": snapshot_id, "scorecard": {"pillars": []}}
            return None

        with patch.object(assess_routes.snapshots, "get_snapshot", AsyncMock(side_effect=_fake_get)), \
                patch.object(assess_routes, "compare_snapshots", lambda b, c: {"delta": "ok"}):
            # Owner: both ids resolve.
            snap, is_error = await self._call_tool("get_snapshot", {"snapshot_id": 1})
            self.assertFalse(is_error)
            self.assertEqual(snap["id"], 1)
            cmp_body, is_error = await self._call_tool("compare_snapshots", {"baseline": 1, "current": 2})
            self.assertFalse(is_error)
            self.assertEqual(cmp_body["delta"], "ok")

            # A different identity: not found (created_by scoping enforced).
            self.app.dependency_overrides[_shared.current_principal] = lambda: "other@x"
            snap, is_error = await self._call_tool("get_snapshot", {"snapshot_id": 1})
            self.assertTrue(is_error)
            cmp_body, is_error = await self._call_tool("compare_snapshots", {"baseline": 1, "current": 2})
            self.assertTrue(is_error)
            self.assertEqual(cmp_body["missing"], [1, 2])


class SchemaEnforcementTest(_McpBase):
    """The advertised inputSchema is enforced BEFORE the handler runs, so a misspelled or
    wrong-typed argument is rejected instead of silently starting a run with defaults."""

    async def test_unknown_field_is_rejected_and_no_run_starts(self):
        with patch.object(runs, "start_run", MagicMock()) as m:
            body, is_error = await self._call_tool(
                "configure_and_run_assessment", {"catalogz": ["c1"]})  # typo
        self.assertTrue(is_error)
        self.assertIn("Unknown field", body["error"])
        self.assertIn("catalogz", body["error"])
        m.assert_not_called()  # the misspelled scope never started an assessment

    async def test_wrong_type_is_rejected(self):
        with patch.object(runs, "start_run", MagicMock()) as m:
            body, is_error = await self._call_tool(
                "configure_and_run_assessment", {"catalogs": "c1"})  # should be an array
        self.assertTrue(is_error)
        self.assertIn("catalogs", body["error"])
        self.assertIn("array", body["error"])
        m.assert_not_called()

    async def test_invalid_workspace_mode_is_rejected(self):
        with patch.object(runs, "start_run", MagicMock()) as m:
            body, is_error = await self._call_tool(
                "configure_and_run_assessment",
                {"workspace_filter": {"mode": "sideways"}})
        self.assertTrue(is_error)
        self.assertIn("workspace_filter.mode", body["error"])
        self.assertIn("include", body["allowed_values"])
        m.assert_not_called()

    async def test_invalid_workspace_id_element_type_is_rejected(self):
        body, is_error = await self._call_tool(
            "configure_and_run_assessment",
            {"workspace_filter": {"mode": "include", "workspace_ids": [123]}})
        self.assertTrue(is_error)
        self.assertIn("workspace_ids", body["error"])

    async def test_null_scope_field_is_rejected_not_dropped(self):
        # None of the schemas allow null; an explicit null must be rejected, not silently
        # dropped by _assess_request_from (which would run with defaults).
        with patch.object(runs, "start_run", MagicMock()) as m:
            body, is_error = await self._call_tool(
                "configure_and_run_assessment", {"catalogs": None})
        self.assertTrue(is_error)
        self.assertIn("catalogs", body["error"])
        m.assert_not_called()


class IdCoercionTest(_McpBase):
    """A snapshot/compare id must be a strict integer — a bool or fractional number is
    rejected and never reaches the assessment handler (so it can't act on a different id)."""

    async def test_bool_id_never_reaches_get_snapshot(self):
        with patch.object(assess_routes, "assess_snapshot", AsyncMock()) as m:
            body, is_error = await self._call_tool("get_snapshot", {"snapshot_id": True})
        self.assertTrue(is_error)
        self.assertIn("snapshot_id", body["error"])
        m.assert_not_called()

    async def test_fractional_id_never_reaches_get_snapshot(self):
        with patch.object(assess_routes, "assess_snapshot", AsyncMock()) as m:
            body, is_error = await self._call_tool("get_snapshot", {"snapshot_id": 3.5})
        self.assertTrue(is_error)
        m.assert_not_called()

    async def test_fractional_id_never_reaches_compare(self):
        with patch.object(assess_routes, "assess_compare", AsyncMock()) as m:
            body, is_error = await self._call_tool(
                "compare_snapshots", {"baseline": 1, "current": 2.5})
        self.assertTrue(is_error)
        m.assert_not_called()

    async def test_null_id_never_reaches_get_snapshot(self):
        with patch.object(assess_routes, "assess_snapshot", AsyncMock()) as m:
            body, is_error = await self._call_tool("get_snapshot", {"snapshot_id": None})
        self.assertTrue(is_error)
        self.assertIn("snapshot_id", body["error"])
        m.assert_not_called()

    async def test_null_compare_id_never_reaches_compare(self):
        with patch.object(assess_routes, "assess_compare", AsyncMock()) as m:
            body, is_error = await self._call_tool(
                "compare_snapshots", {"baseline": 1, "current": None})
        self.assertTrue(is_error)
        m.assert_not_called()


class EnvelopeTest(_McpBase):
    """JSON-RPC 2.0 envelope validation (codes and id handling)."""

    async def test_parse_error_is_32700(self):
        resp = await self.client.post("/api/mcp", content=b"{not valid json",
                                      headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 200)
        err = resp.json()["error"]
        self.assertEqual(err["code"], -32700)
        self.assertIsNone(resp.json()["id"])

    async def test_non_string_method_is_invalid_request(self):
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": 123})
        err = resp.json()["error"]
        self.assertEqual(err["code"], -32600)

    async def test_unknown_but_valid_method_is_method_not_found(self):
        resp = await self._rpc("does/not/exist")
        self.assertEqual(resp.json()["error"]["code"], -32601)

    async def test_bad_id_type_returns_null_id_and_invalid_request(self):
        resp = await self.client.post(
            "/api/mcp", json={"jsonrpc": "2.0", "id": {"nested": 1}, "method": "ping"})
        envelope = resp.json()
        self.assertEqual(envelope["error"]["code"], -32600)
        self.assertIsNone(envelope["id"])  # an object id must NOT be echoed back

    async def test_present_but_scalar_params_is_rejected_not_coerced(self):
        resp = await self.client.post(
            "/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": False})
        err = resp.json()["error"]
        self.assertEqual(err["code"], -32600)
        self.assertIn("params", err["message"])

    async def test_wrong_jsonrpc_version_is_invalid_request(self):
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "1.0", "id": 1, "method": "ping"})
        self.assertEqual(resp.json()["error"]["code"], -32600)

    async def test_ping_returns_empty_result(self):
        resp = await self._rpc("ping")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], {})

    async def test_idless_message_with_missing_method_is_error_not_notification(self):
        # A malformed id-less message must NOT be swallowed as a notification (202).
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "2.0"})  # no method, no id
        self.assertEqual(resp.status_code, 200)
        envelope = resp.json()
        self.assertEqual(envelope["error"]["code"], -32600)
        self.assertIsNone(envelope["id"])

    async def test_idless_message_with_non_string_method_is_error_not_notification(self):
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "method": 123})
        self.assertEqual(resp.status_code, 200)
        envelope = resp.json()
        self.assertEqual(envelope["error"]["code"], -32600)
        self.assertIsNone(envelope["id"])

    async def test_idless_message_with_bad_jsonrpc_version_is_error_not_notification(self):
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "1.0", "method": "ping"})
        self.assertEqual(resp.status_code, 200)
        envelope = resp.json()
        self.assertEqual(envelope["error"]["code"], -32600)
        self.assertIsNone(envelope["id"])

    async def test_well_formed_idless_notification_is_dropped(self):
        # A genuinely well-formed id-less message (valid version + string method, no id) is
        # a notification: dropped with HTTP 202 and no body.
        resp = await self.client.post("/api/mcp", json={"jsonrpc": "2.0", "method": "notifications/x"})
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.content, b"")


class BatchTest(_McpBase):
    async def test_batch_answers_requests_and_drops_notifications(self):
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},  # notification → no reply
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        resp = await self.client.post("/api/mcp", json=batch)
        self.assertEqual(resp.status_code, 200)
        responses = resp.json()
        self.assertEqual(len(responses), 2)  # the notification produced no response
        by_id = {r["id"]: r for r in responses}
        self.assertEqual(by_id[1]["result"], {})
        self.assertIn("tools", by_id[2]["result"])

    async def test_mixed_batch_reports_per_item_errors(self):
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2, "method": 999},  # invalid envelope
        ]
        resp = await self.client.post("/api/mcp", json=batch)
        responses = resp.json()
        by_id = {r["id"]: r for r in responses}
        self.assertEqual(by_id[1]["result"], {})
        self.assertEqual(by_id[2]["error"]["code"], -32600)

    async def test_all_notification_batch_gets_202(self):
        batch = [{"jsonrpc": "2.0", "method": "notifications/initialized"}]
        resp = await self.client.post("/api/mcp", json=batch)
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.content, b"")

    async def test_batch_malformed_idless_item_is_error_well_formed_notification_dropped(self):
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": 123},                      # malformed id-less → error
            {"jsonrpc": "2.0", "method": "notifications/initialized"},  # well-formed notify → dropped
        ]
        resp = await self.client.post("/api/mcp", json=batch)
        self.assertEqual(resp.status_code, 200)
        responses = resp.json()
        # Two responses: the ping result and the malformed item's error (notification dropped).
        self.assertEqual(len(responses), 2)
        codes = [r.get("error", {}).get("code") for r in responses]
        self.assertIn(-32600, codes)
        # The malformed id-less item's error carries a null id.
        err = next(r for r in responses if "error" in r)
        self.assertIsNone(err["id"])


class SnapshotToolInvocationTest(_McpBase):
    async def test_list_snapshots_and_cancel_run_invoke_the_handlers(self):
        with patch.object(assess_routes.snapshots, "list_snapshots",
                          AsyncMock(return_value=[{"id": 7}])):
            body, is_error = await self._call_tool("list_snapshots", {})
        self.assertFalse(is_error)
        self.assertEqual(body["snapshots"], [{"id": 7}])

        # cancel_run on a live run returns {cancelled: true}.
        with patch.object(runs, "run_assessment_stream", _complete_stream()), \
                patch.object(runs, "cancel_run", return_value=True):
            body, is_error = await self._call_tool("cancel_run", {"run_id": "whatever"})
        self.assertFalse(is_error)
        self.assertTrue(body["cancelled"])


if __name__ == "__main__":
    unittest.main()

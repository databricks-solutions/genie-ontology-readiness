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

import unittest
from unittest.mock import AsyncMock, patch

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

    async def _rpc(self, method, params=None, msg_id=1):
        body = {"jsonrpc": "2.0", "method": method}
        if msg_id is not None:
            body["id"] = msg_id
        if params is not None:
            body["params"] = params
        return await self.client.post("/api/mcp", json=body)

    async def _call_tool(self, name, arguments=None, msg_id=1):
        """Invoke a tool and return (structuredContent, is_error)."""
        resp = await self._rpc("tools/call", {"name": name, "arguments": arguments or {}}, msg_id)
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

    async def test_invalid_pillar_key_is_rejected_as_tool_error(self):
        body, is_error = await self._call_tool("run_pillar", {"pillar_key": "not_a_pillar"})
        self.assertTrue(is_error)
        self.assertIn("Unknown pillar", body["error"])
        self.assertIn("uc_foundation", body["valid_keys"])

    async def test_missing_pillar_key_is_rejected(self):
        body, is_error = await self._call_tool("run_pillar", {})
        self.assertTrue(is_error)
        self.assertIn("pillar_key", body["error"])


class IdentityTest(_McpBase):
    async def test_run_is_scoped_to_the_resolved_principal_no_escalation(self):
        """A run started as one principal is invisible to another — the MCP tools resolve
        ownership through the same ``current_principal`` path as the REST routes, so there
        is no way to read another identity's run by guessing its id."""
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            started, _ = await self._call_tool("configure_and_run_assessment", {})
            run_id = started["run_id"]
            await self._await_run(run_id)

            # Owner can read it.
            status, is_error = await self._call_tool("get_run_status", {"run_id": run_id})
            self.assertFalse(is_error)
            self.assertEqual(status["state"], "finished")

            # Switch the resolved identity to a different principal.
            self.app.dependency_overrides[_shared.current_principal] = lambda: "someone-else@x"
            status, is_error = await self._call_tool("get_run_status", {"run_id": run_id})
            self.assertTrue(is_error)  # 404 → tool error; the other user cannot see it
            self.assertIn("no longer available", status["error"])


if __name__ == "__main__":
    unittest.main()

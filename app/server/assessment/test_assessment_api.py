"""Programmatic assessment API (#190).

Covers BOTH paths an HTTP client uses without parsing SSE:

* full assessment — configure scope -> start -> poll status / fetch the scorecard,
  including the blocking "run + wait" option and that the result stays readable with
  Lakebase history off;
* single pillar — run one named pillar in isolation, its graceful-degradation
  (``available: false``) path, and an invalid key -> 400;

plus that per-call behavior flags are honored (effective = request -> deployed
default) and that the blocking wait is bounded by the run cap.

Style mirrors ``test_runs.py``: ``run_assessment_stream`` / ``PROBES`` /
``prime_request_sources`` are patched so the suite is hermetic (no warehouse), and
the HTTP surface is driven with an httpx ``ASGITransport`` TestClient.
"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from server import behavior_flags, config, sql_client
from server import workspace_filter as wf
from server.assessment import probes, runs, scoring
from server.routes import _shared
from server.routes import assess as assess_routes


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


class _RouteBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.principal = "a@x"
        app = FastAPI()
        app.include_router(assess_routes.router, prefix="/api")
        app.dependency_overrides[_shared.current_principal] = lambda: self.principal
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        # Hermetic history: off, and never touch Lakebase.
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
        behavior_flags.clear_behavior_overrides()


class FullAssessmentApiTest(_RouteBase):
    async def test_start_then_status_and_result_without_sse(self):
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            start = await self.client.post("/api/assess/runs", json={"catalogs": ["c1"]})
            self.assertEqual(start.status_code, 200)
            run_id = start.json()["run_id"]
            # Let the background run finish.
            task = runs._runs[run_id].task
            if task:
                await task

            status = await self.client.get(f"/api/assess/runs/{run_id}")
            self.assertEqual(status.status_code, 200)
            body = status.json()
            self.assertEqual(body["run_id"], run_id)
            self.assertEqual(body["state"], "finished")
            self.assertIsNone(body["error"])
            self.assertEqual(body["scope"]["catalogs"], ["c1"])
            self.assertTrue(body["scope_hash"])

            result = await self.client.get(f"/api/assess/runs/{run_id}/result")
            self.assertEqual(result.status_code, 200)
            sc = result.json()
            self.assertEqual(sc["overall"]["score"], 42.0)
            self.assertEqual(sc["pillars"][0]["key"], "metadata")
            self.assertEqual(sc["scope"]["catalogs"], ["c1"])
            # Readable with history OFF (snapshot not saved) — straight off the run.
            self.assertEqual(sc.get("snapshot_saved"), False)

    async def test_run_plus_wait_returns_the_scorecard_in_one_call(self):
        with patch.object(runs, "run_assessment_stream", _complete_stream()):
            r = await self.client.post("/api/assess/runs?wait=5", json={"catalogs": ["c1"]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["overall"]["score"], 42.0)
        self.assertEqual(body["pillars"][0]["key"], "metadata")

    async def test_result_long_poll_waits_for_completion(self):
        gate = asyncio.Event()

        def slow_stream():
            async def _stream():
                await gate.wait()
                yield {"type": "pillar", "pillar": {"key": "metadata", "score": 1.0}}
                yield {"type": "complete", "overall": {"score": 7.0}, "pillars": [], "top_gaps": []}
            return _stream

        with patch.object(runs, "run_assessment_stream", slow_stream()):
            start = await self.client.post("/api/assess/runs", json={})
            run_id = start.json()["run_id"]
            # Still running: a bare result fetch is a 202 status, not a scorecard.
            pending = await self.client.get(f"/api/assess/runs/{run_id}/result")
            self.assertEqual(pending.status_code, 202)
            self.assertEqual(pending.json()["state"], "running")

            async def release():
                await asyncio.sleep(0.05)
                gate.set()

            releaser = asyncio.create_task(release())
            done = await self.client.get(f"/api/assess/runs/{run_id}/result?wait=5")
            await releaser
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()["overall"]["score"], 7.0)

    async def test_unknown_run_is_404_for_status_and_result(self):
        for path in ("/api/assess/runs/nope", "/api/assess/runs/nope/result"):
            r = await self.client.get(path)
            self.assertEqual(r.status_code, 404)
            self.assertIn("no longer available", r.json()["error"])

    async def test_active_literal_route_not_shadowed_by_run_id(self):
        # `/assess/runs/active` must still hit the active-run endpoint, not be parsed
        # as a run id by `/assess/runs/{run_id}`.
        r = await self.client.get("/api/assess/runs/active")
        self.assertEqual(r.status_code, 200)
        self.assertIn("run_id", r.json())
        self.assertIn("viewer", r.json())


class SinglePillarApiTest(_RouteBase):
    def _patch_probe(self, probe_result):
        async def _probe():
            return probe_result
        return patch.object(scoring, "PROBES", {"metadata": _probe}), \
            patch.object(scoring, "prime_request_sources", AsyncMock(return_value={}))

    async def test_single_pillar_returns_isolated_score_and_findings(self):
        result = {"available": True, "score": 65.0, "signals": [{"label": "Tables", "value": 10}],
                  "gaps": ["Add comments"], "metrics": {"tables": 10}}
        p1, p2 = self._patch_probe(result)
        with p1, p2:
            r = await self.client.post("/api/assess/pillars/metadata", json={"catalogs": ["c1"]})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["key"], "metadata")
        self.assertEqual(body["score"], 65.0)
        self.assertTrue(body["available"])
        # The contract fields are all present.
        for field in ("key", "score", "level", "available", "signals", "gaps",
                      "metrics", "identity", "source_queries"):
            self.assertIn(field, body)
        self.assertEqual(body["signals"], [{"label": "Tables", "value": 10}])
        self.assertEqual(body["gaps"], ["Add comments"])

    async def test_single_pillar_graceful_degradation_available_false(self):
        result = {"available": False, "score": 0.0, "signals": [], "gaps": [],
                  "note": "Not readable for this identity.", "metrics": {},
                  "unavailable_reason": "insufficient_permission"}
        p1, p2 = self._patch_probe(result)
        with p1, p2:
            r = await self.client.post("/api/assess/pillars/metadata", json={})
        self.assertEqual(r.status_code, 200)  # degradation is NOT an error
        body = r.json()
        self.assertFalse(body["available"])
        self.assertEqual(body["score"], 0.0)
        self.assertEqual(body["unavailable_reason"], "insufficient_permission")

    async def test_invalid_pillar_key_is_400(self):
        r = await self.client.post("/api/assess/pillars/not_a_pillar", json={})
        self.assertEqual(r.status_code, 400)
        body = r.json()
        self.assertIn("Unknown pillar", body["error"])
        self.assertIn("uc_foundation", body["valid_keys"])

    async def test_per_call_behavior_flags_are_honored(self):
        captured = {}

        async def _probe():
            captured["force_sp"] = behavior_flags.effective(
                behavior_flags.force_sp_override(), config.FORCE_SP)
            captured["pages"] = behavior_flags.effective(
                behavior_flags.assess_uc_pages_override(), config.ASSESS_UC_PAGES)
            captured["mcp"] = behavior_flags.effective(
                behavior_flags.probe_genie_mcp_override(), config.PROBE_GENIE_MCP)
            return {"available": True, "score": 1.0, "signals": [], "gaps": [], "metrics": {}}

        patches = (patch.object(scoring, "PROBES", {"metadata": _probe}),
                   patch.object(scoring, "prime_request_sources", AsyncMock(return_value={})),
                   patch.object(config, "FORCE_SP", False),
                   patch.object(config, "ASSESS_UC_PAGES", False),
                   patch.object(config, "PROBE_GENIE_MCP", False))
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            # With overrides on the request → effective reflects the request.
            r = await self.client.post("/api/assess/pillars/metadata", json={
                "force_sp": True, "assess_uc_pages": True, "probe_genie_mcp": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(captured, {"force_sp": True, "pages": True, "mcp": True})

            # With NO overrides → effective falls back to the deployed defaults, and
            # the previous request's overrides do NOT leak into this one.
            r = await self.client.post("/api/assess/pillars/metadata", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(captured, {"force_sp": False, "pages": False, "mcp": False})


class SinglePillarContextIsolationTest(unittest.IsolatedAsyncioTestCase):
    """``run_single_pillar`` runs in its own task context, so nothing it sets (token,
    scope, behavior flags, the primed source cache) leaks back to the caller, and two
    sequential calls with different scopes/identities never reuse each other's state —
    even on failure or cancellation (review BLOCKING 1)."""

    def tearDown(self):
        # Prove the CALLER context is clean; also defensively reset for later tests.
        self.assertIsNone(config.get_user_token())
        self.assertIsNone(wf.get_catalog_scope())
        self.assertIsNone(behavior_flags.force_sp_override())
        self.assertIsNone(probes._request_sources.get())
        behavior_flags.clear_behavior_overrides()
        config.set_user_token(None)

    def _capturing_probe(self, sink):
        async def _probe():
            sink.append({
                "token": config.get_user_token(),
                "catalogs": wf.get_catalog_scope(),
                "mcp": behavior_flags.effective(
                    behavior_flags.probe_genie_mcp_override(), config.PROBE_GENIE_MCP),
                "primed": probes._request_sources.get(),
            })
            return {"available": True, "score": 1.0, "signals": [], "gaps": [], "metrics": {}}
        return _probe

    async def test_sequential_calls_are_not_contaminated(self):
        seen = []

        async def resolve():
            # Resolution reflects the scope active in the current (task) context.
            return {"catalogs": list(wf.get_catalog_scope() or [])}

        with patch.object(scoring, "PROBES", {"metadata": self._capturing_probe(seen)}), \
             patch.object(probes, "_do_resolve_sources", AsyncMock(side_effect=resolve)), \
             patch.object(config, "PROBE_GENIE_MCP", False):
            await scoring.run_single_pillar("metadata", user_token="tok1", catalogs=["c1"])
            await scoring.run_single_pillar("metadata", user_token="tok2", catalogs=["c2"],
                                            probe_genie_mcp=True)

        # Each call saw ITS OWN token / scope / flags and its own primed resolution.
        self.assertEqual(seen[0]["token"], "tok1")
        self.assertEqual(seen[0]["catalogs"], ["c1"])
        self.assertIs(seen[0]["mcp"], False)
        self.assertEqual(seen[0]["primed"], {"catalogs": ["c1"]})
        self.assertEqual(seen[1]["token"], "tok2")
        self.assertEqual(seen[1]["catalogs"], ["c2"])
        self.assertIs(seen[1]["mcp"], True)
        self.assertEqual(seen[1]["primed"], {"catalogs": ["c2"]})
        # tearDown asserts the caller context is clean after both calls.

    async def test_context_restored_when_priming_fails(self):
        with patch.object(scoring, "PROBES", {"metadata": AsyncMock()}), \
             patch.object(probes, "_do_resolve_sources", AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await scoring.run_single_pillar("metadata", user_token="tok", catalogs=["c1"])
        # tearDown asserts the caller context is still clean after the failure.

    async def test_context_restored_on_cancellation(self):
        started = asyncio.Event()

        async def hang():
            started.set()
            await asyncio.Event().wait()  # never resolves

        with patch.object(scoring, "PROBES", {"metadata": hang}), \
             patch.object(probes, "_do_resolve_sources", AsyncMock(return_value={"catalogs": []})):
            task = asyncio.ensure_future(
                scoring.run_single_pillar("metadata", user_token="tok", catalogs=["c1"]))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        # tearDown asserts the caller context is still clean after the cancellation.


class FullRunRealCompositionTest(unittest.IsolatedAsyncioTestCase):
    """Exercise the REAL scoring composition in a background run (external reads
    mocked), asserting that per-request behavior flags propagate into the run task and
    that an ``available: false`` probe flows through assembly to the scorecard (review
    non-blocking: the flag-storage test couldn't catch an unused flag)."""

    def tearDown(self):
        for r in list(runs._runs.values()):
            if r.task and not r.task.done():
                r.task.cancel()
        runs._runs.clear()
        behavior_flags.clear_behavior_overrides()
        config.set_user_token(None)

    async def test_flags_reach_the_probe_and_unavailable_flows_through(self):
        captured = {}

        async def probe_metadata():
            captured["force_sp"] = behavior_flags.effective(
                behavior_flags.force_sp_override(), config.FORCE_SP)
            captured["mcp"] = behavior_flags.effective(
                behavior_flags.probe_genie_mcp_override(), config.PROBE_GENIE_MCP)
            captured["token"] = config.get_user_token()
            return {"available": False, "score": 0.0, "signals": [], "gaps": [],
                    "metrics": {}, "note": "not readable", "unavailable_reason": "insufficient_permission"}

        with patch.object(scoring, "PROBES", {"metadata": probe_metadata}), \
             patch.object(scoring, "prime_request_sources", AsyncMock(return_value={})), \
             patch.object(runs.snapshots, "save_snapshot", AsyncMock(return_value=None)), \
             patch.object(config, "FORCE_SP", False), \
             patch.object(config, "PROBE_GENIE_MCP", False):
            # run_assessment_stream is the REAL composition here (not replaced).
            run = runs.start_run("a@x", "user-tok", None, None, None,
                                 behavior={"force_sp": True, "probe_genie_mcp": True})
            await run.task

        # The override reached the probe inside the background run task.
        self.assertIs(captured["force_sp"], True)
        self.assertIs(captured["mcp"], True)
        # force_sp=True hides the forwarded token from get_user_token (SP-only).
        self.assertIsNone(captured["token"])

        result = runs.run_result(run)
        self.assertIsNotNone(result)
        pillar = next(p for p in result["pillars"] if p["key"] == "metadata")
        self.assertFalse(pillar["available"])
        self.assertEqual(pillar["score"], 0.0)
        self.assertEqual(pillar["unavailable_reason"], "insufficient_permission")


class RunHelpersTest(unittest.IsolatedAsyncioTestCase):
    """The in-memory status/result/wait helpers the API is built on (runs.py)."""

    def tearDown(self):
        for r in list(runs._runs.values()):
            if r.task and not r.task.done():
                r.task.cancel()
        runs._runs.clear()

    async def test_status_and_result_from_a_completed_run(self):
        run = runs.AssessmentRun(id="r1", principal="a@x", scope={"catalogs": ["c1"]})
        run.append({"type": "pillar", "pillar": {"key": "metadata"}})
        run.append({"type": "complete", "overall": {"score": 80.0},
                    "pillars": [{"key": "metadata"}], "top_gaps": [],
                    "scope": {"catalogs": ["c1"]}, "scope_hash": "h", "snapshot_saved": False})
        run.finish()

        status = runs.run_status(run)
        self.assertEqual(status["state"], "finished")
        self.assertIsNone(status["error"])
        self.assertEqual(status["scope"], {"catalogs": ["c1"]})

        result = runs.run_result(run)
        self.assertEqual(result["overall"]["score"], 80.0)
        self.assertEqual(result["scope_hash"], "h")
        self.assertEqual(result["snapshot_saved"], False)

    async def test_result_is_none_until_complete(self):
        run = runs.AssessmentRun(id="r2", principal="a@x")
        self.assertIsNone(runs.run_result(run))
        self.assertEqual(runs.run_status(run)["state"], "running")

    async def test_error_run_reports_error_state_and_message(self):
        run = runs.AssessmentRun(id="r3", principal="a@x")
        run.append({"type": "error", "error": "boom", "reason": "failed"})
        run.finish()
        status = runs.run_status(run)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["error"], "boom")
        self.assertIsNone(runs.run_result(run))

    async def test_wait_is_bounded_by_the_run_cap(self):
        run = runs.AssessmentRun(id="r4", principal="a@x")  # never finishes
        with patch.object(runs, "MAX_RUN_SECONDS", 0.1):
            t0 = time.monotonic()
            done = await runs.wait_for_done(run, timeout=1e9)
            elapsed = time.monotonic() - t0
        self.assertFalse(done)
        self.assertLess(elapsed, 1.0)  # clamped to the cap, not the 1e9 request

    async def test_wait_returns_true_when_run_finishes(self):
        run = runs.AssessmentRun(id="r5", principal="a@x")

        async def finish_soon():
            await asyncio.sleep(0.02)
            run.append({"type": "complete", "overall": {}, "pillars": [], "top_gaps": []})
            run.finish()

        task = asyncio.create_task(finish_soon())
        done = await runs.wait_for_done(run, timeout=5)
        await task
        self.assertTrue(done)


class RealConsumerOverrideTest(unittest.IsolatedAsyncioTestCase):
    """The per-request behavior overrides must steer the ACTUAL flag consumers — the
    real ``probe_domains`` Pages branch and the real ``enrich_genie_probe`` Genie-MCP
    branch — not just a stand-in probe that echoes the effective value. Each case
    includes a FALSE override layered over a TRUE deployment default (the #190 seam):
    the override, not the deployed knob, decides which branch runs."""

    def tearDown(self):
        behavior_flags.clear_behavior_overrides()

    async def _run_domains(self, *, deploy_pages, override):
        """Run the real probe_domains hermetically and return whether the Pages API
        (``_native_pages``) was awaited — i.e. whether the opt-in Pages branch ran."""
        native_pages = AsyncMock(return_value={"status": "ok", "pages": []})

        async def run_sql(sql, **kw):
            return [{"used_domains": "1", "assignments": "9"}] if "used_domains" in sql else []

        behavior_flags.set_behavior_overrides(assess_uc_pages=override)
        with patch.object(probes, "ASSESS_UC_PAGES", deploy_pages), \
             patch.object(probes, "_native_domains",
                          AsyncMock(return_value={"status": "ok",
                                                  "domains": [{"domain_id": "1", "tag_key": "Finance"}]})), \
             patch.object(probes, "_native_pages", native_pages), \
             patch.object(probes, "_resolve_sources",
                          AsyncMock(return_value={"system_ok": True, "catalogs": ["cp"], "schemas": None})), \
             patch.object(probes, "get_catalog_scope", return_value=None), \
             patch.object(probes, "execute_sql", side_effect=run_sql), \
             patch.object(probes, "_scalar", AsyncMock(return_value=5)):
            await probes.probe_domains()
        return native_pages.await_count > 0

    async def test_pages_true_override_runs_branch_against_false_deploy(self):
        self.assertTrue(await self._run_domains(deploy_pages=False, override=True))

    async def test_pages_false_override_skips_branch_against_true_deploy(self):
        # FALSE override over a TRUE deployment default: the Pages branch must NOT run.
        self.assertFalse(await self._run_domains(deploy_pages=True, override=False))

    async def test_pages_no_override_follows_true_deploy_default(self):
        self.assertTrue(await self._run_domains(deploy_pages=True, override=None))

    async def _run_genie(self, *, deploy_mcp, override):
        """Run the real enrich_genie_probe hermetically and return whether the live
        Genie-MCP probe (``genie_mcp.run_mcp_probes``) was awaited."""
        probe = {"metrics": {"genie_agents": 1}, "signals": [], "gaps": [], "score": 50.0}
        row = {"space_id": "01f1aaaa", "agent": "01f1aaaa", "type": "Standalone"}
        mcp = AsyncMock(return_value={"summary": {"status": "ok"}, "per_space": {}})

        behavior_flags.set_behavior_overrides(probe_genie_mcp=override)
        with patch.object(probes, "PROBE_GENIE_MCP", deploy_mcp), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=[row])), \
             patch.object(probes, "_resolve_genie_names_rest", AsyncMock(return_value={"01f1aaaa": "Agent"})), \
             patch.object(probes, "_genie_curation", AsyncMock(return_value=[{"title": "Agent"}])), \
             patch.object(probes.genie_mcp, "run_mcp_probes", mcp):
            await probes.enrich_genie_probe(probe)
        return mcp.await_count > 0

    async def test_genie_mcp_true_override_runs_branch_against_false_deploy(self):
        self.assertTrue(await self._run_genie(deploy_mcp=False, override=True))

    async def test_genie_mcp_false_override_skips_branch_against_true_deploy(self):
        # FALSE override over a TRUE deployment default: the MCP probe must NOT run.
        self.assertFalse(await self._run_genie(deploy_mcp=True, override=False))

    async def test_genie_mcp_no_override_follows_true_deploy_default(self):
        self.assertTrue(await self._run_genie(deploy_mcp=True, override=None))


class RestForceSpOverrideTest(unittest.IsolatedAsyncioTestCase):
    """The REST Domains read (``_native_domains``) must attribute identity off the
    EFFECTIVE force_sp. A request may override a deployed FORCE_SP=True with
    force_sp=False, re-enabling OBO; the successful OBO read must then record `obo`
    (via record_rest_identity), not `sp_forced_env` (#190, BLOCKING)."""

    def tearDown(self):
        behavior_flags.clear_behavior_overrides()
        config.set_user_token(None)

    async def test_false_override_over_forced_env_deploy_records_obo(self):
        sql_client.start_identity_capture()
        behavior_flags.set_behavior_overrides(force_sp=False)
        config.set_user_token("viewer-tok")  # a forwarded viewer token is present

        async def _list_ok(host, headers):
            return "ok", [{"domain_id": "1", "tag_key": "Finance"}]

        # Deployed FORCE_SP=True everywhere it is read (sql_client's attribution and
        # config.get_user_token both key off the effective value).
        with patch.object(sql_client, "FORCE_SP", True), \
             patch.object(config, "FORCE_SP", True), \
             patch.object(probes, "get_workspace_host", return_value="https://example.cloud.databricks.com"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer viewer"}), \
             patch.object(probes, "_list_domains", side_effect=_list_ok):
            res = await probes._native_domains()
        self.assertEqual(res["status"], "ok")
        resolved = sql_client.resolved_identity()
        self.assertEqual(resolved["via"], "obo")
        self.assertEqual(resolved["ran_as"], "user")


if __name__ == "__main__":
    unittest.main()

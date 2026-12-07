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

from server import behavior_flags, config
from server.assessment import runs
from server.assessment import scoring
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
            captured["space"] = behavior_flags.effective(
                behavior_flags.genie_space_id_override(), config.GENIE_SPACE_ID)
            return {"available": True, "score": 1.0, "signals": [], "gaps": [], "metrics": {}}

        patches = (patch.object(scoring, "PROBES", {"metadata": _probe}),
                   patch.object(scoring, "prime_request_sources", AsyncMock(return_value={})),
                   patch.object(config, "FORCE_SP", False),
                   patch.object(config, "ASSESS_UC_PAGES", False),
                   patch.object(config, "PROBE_GENIE_MCP", False),
                   patch.object(config, "GENIE_SPACE_ID", "deployed-default"))
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            # With overrides on the request → effective reflects the request.
            r = await self.client.post("/api/assess/pillars/metadata", json={
                "force_sp": True, "assess_uc_pages": True,
                "probe_genie_mcp": True, "genie_space_id": "req-space"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(captured, {"force_sp": True, "pages": True, "mcp": True, "space": "req-space"})

            # With NO overrides → effective falls back to the deployed defaults, and
            # the previous request's overrides do NOT leak into this one.
            r = await self.client.post("/api/assess/pillars/metadata", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(captured, {"force_sp": False, "pages": False, "mcp": False,
                                        "space": "deployed-default"})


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


if __name__ == "__main__":
    unittest.main()

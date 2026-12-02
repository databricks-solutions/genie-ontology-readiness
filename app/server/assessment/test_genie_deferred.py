"""Audit results are independent of optional, cached REST enrichment (#174)."""

import asyncio
import copy
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes, scoring


class DeferredGenieTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_returns_without_starting_rest(self):
        with patch.object(probes, "_genie_audit_counts", AsyncMock(return_value={"total": 1, "active_30d": 1})), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=[])), \
             patch.object(probes, "_genie_curation", AsyncMock(side_effect=AssertionError("REST on critical path"))) as curation, \
             patch.object(probes, "_resolve_genie_names_rest", AsyncMock()) as titles:
            result = await asyncio.wait_for(probes.probe_genie_agents(), 1)
        self.assertTrue(result["available"])
        self.assertEqual(result["metrics"]["enrichment_status"], "deferred")
        curation.assert_not_awaited()
        titles.assert_not_awaited()

    async def test_stream_delivers_score_before_enrichment_and_keeps_final_update(self):
        release = asyncio.Event()
        probe = {"available": True, "score": 71, "signals": [], "gaps": [], "metrics": {"spaces": []}}

        async def enrich(value):
            await release.wait()
            return {**value, "metrics": {"spaces": [{"title": "Enriched"}]}}

        with patch.object(scoring, "PROBES", {"genie_agents": AsyncMock(return_value=probe)}), \
             patch.object(scoring, "prime_request_sources", AsyncMock()), \
             patch.object(scoring, "enrich_genie_probe", side_effect=enrich):
            stream = scoring.run_assessment_stream()
            try:
                first = await asyncio.wait_for(anext(stream), 1)
                self.assertEqual(first["type"], "pillar")
                self.assertEqual(first["pillar"]["score"], 71)
                self.assertFalse(release.is_set())
                release.set()
                events = [event async for event in stream]
            finally:
                await stream.aclose()
        self.assertEqual(events[-1]["type"], "complete")
        final = events[-1]["pillars"][0]
        self.assertEqual(final["score"], first["pillar"]["score"])
        self.assertEqual(final["metrics"]["spaces"][0]["title"], "Enriched")
        self.assertEqual(first["pillar"]["metrics"]["spaces"], [])

    async def test_enrichment_copies_rows_and_keeps_score(self):
        original = {"score": 71, "metrics": {}, "drill_down": {"rows": [
            {"space_id": "01f1aaaa", "agent": "01f1aaaa", "type": "Standalone"}]}}
        before = copy.deepcopy(original)
        with patch.object(probes, "_resolve_genie_names_rest", AsyncMock(return_value={"01f1aaaa": "Title"})), \
             patch.object(probes, "_genie_curation", AsyncMock(return_value=[{"title": "Title"}])):
            result = await probes.enrich_genie_probe(original)
        self.assertEqual(original, before)
        self.assertEqual(result["score"], 71)
        self.assertEqual(result["drill_down"]["rows"][0]["agent"], "Title")

    async def test_empty_drill_down_enrichment_completes_with_unchanged_score(self):
        # Zero agents and a missing drill-down despite an observed agent both
        # produce drill_down=None; neither means advisory enrichment failed.
        for total in (0, 1):
            with self.subTest(total=total):
                with patch.object(probes, "_genie_audit_counts", AsyncMock(return_value={"total": total, "active_30d": 0})), \
                     patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=[])), \
                     patch.object(probes, "_genie_get", AsyncMock(side_effect=AssertionError("nothing to fetch"))) as fetch:
                    original = await probes.probe_genie_agents()
                    self.assertTrue(original["available"])
                    self.assertIsNone(original["drill_down"])
                    result = await probes.enrich_genie_probe(original)
                self.assertEqual(result["metrics"]["enrichment_status"], "complete")
                self.assertEqual(result["metrics"]["spaces"], [])
                self.assertEqual(result["drill_down"], {"rows": []})
                self.assertEqual(result["score"], original["score"])
                self.assertIsNone(original["drill_down"])
                fetch.assert_not_awaited()

    async def test_genie_and_adoption_emit_progress_even_on_failed_reads(self):
        queue = asyncio.Queue()
        token = probes._progress_sink.set(queue)
        try:
            with patch.object(probes, "execute_sql", AsyncMock(side_effect=RuntimeError("unavailable"))):
                await probes.probe_genie_agents()
                await probes.probe_adoption()
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
            self.assertEqual({e["key"] for e in events}, {"genie_agents", "adoption"})
            self.assertTrue(all(e["type"] == "pillar_progress" and e["detail"] for e in events))
        finally:
            probes._progress_sink.reset(token)


class FakeResponse:
    def __init__(self, status, data):
        self.status, self.data = status, data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.data


class GenieBatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        probes._genie_cache.clear()
        self.addCleanup(probes._genie_cache.clear)

    async def test_session_reuse_permission_isolation_cache_expiry_and_identity(self):
        calls = []
        status = {"01f1aaaa": 403, "01f1bbbb": 200}

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url, **kwargs):
                sid = url.rsplit("/", 1)[-1]
                calls.append(sid)
                return FakeResponse(status[sid], {"title": "Readable", "serialized_space": {}})

        rows = [{"space_id": sid, "agent": sid} for sid in status]
        with patch.object(probes.aiohttp, "ClientSession", return_value=Session()) as sessions, \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "test"}), \
             patch.dict(probes.os.environ, {"DATABRICKS_CLIENT_ID": "test-sp"}), \
             patch.object(probes.time, "monotonic", return_value=100) as now:
            first = await probes._genie_curation(rows)
            self.assertEqual(sessions.call_count, 1)  # two agents, one session
            self.assertFalse(first[0]["readable"])
            self.assertTrue(first[1]["readable"])
            second = await probes._genie_curation(rows)
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 2)  # success AND 403 cached independently
            status["01f1aaaa"] = 200
            now.return_value = 100 + probes._GENIE_CACHE_TTL + 1
            third = await probes._genie_curation(rows)
            self.assertTrue(all(r["readable"] for r in third))
            self.assertEqual(len(calls), 4)
            with patch.dict(probes.os.environ, {"DATABRICKS_CLIENT_ID": "different-sp"}):
                await probes._genie_curation(rows)
            self.assertEqual(len(calls), 6)
            with patch.object(probes, "get_workspace_host", return_value="https://other.example.com"):
                await probes._genie_curation(rows)
            self.assertEqual(len(calls), 8)

    async def test_titles_cache_success_and_permission_failure(self):
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url, **kwargs):
                return FakeResponse(403 if url.endswith("aaaa") else 200, {"title": "Title"})

        with patch.object(probes.aiohttp, "ClientSession", return_value=Session()), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "test"}):
            first = await probes._resolve_genie_names_rest(["01f1aaaa", "01f1bbbb"])
            self.assertEqual(first, {"01f1bbbb": "Title"})
            self.assertEqual(len(probes._genie_cache), 2)
            with patch.object(Session, "get", side_effect=AssertionError("cache miss")):
                self.assertEqual(await probes._resolve_genie_names_rest(["01f1aaaa", "01f1bbbb"]), first)

    async def test_throttle_backoff_and_transient_failures_are_not_cached(self):
        responses = [FakeResponse(429, {}), FakeResponse(200, {"title": "Recovered"}),
                     FakeResponse(503, {}), FakeResponse(503, {})]

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, *args, **kwargs):
                return responses.pop(0)

        with patch.object(probes.aiohttp, "ClientSession", return_value=Session()), \
             patch.object(probes.asyncio, "sleep", AsyncMock()) as backoff:
            self.assertEqual(await probes._genie_space_title("https://example.com", {}, "01f1aaaa"), "Recovered")
            self.assertIsNone(await probes._genie_space_title("https://example.com", {}, "01f1bbbb"))
        self.assertEqual(backoff.await_count, 2)
        backoff.assert_awaited_with(0.5)
        self.assertEqual(len(probes._genie_cache), 1)

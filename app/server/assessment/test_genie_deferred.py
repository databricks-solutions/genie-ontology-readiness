"""Audit results are independent of optional, cached REST enrichment (#174)."""

import asyncio
import copy
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes, scoring
from server.sql_client import record_query


class DeferredGenieTest(unittest.IsolatedAsyncioTestCase):
    async def test_probe_returns_without_starting_drill_down_or_rest(self):
        with patch.object(probes, "_genie_audit_counts", AsyncMock(return_value={"total": 1, "active_30d": 1})), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(side_effect=AssertionError("SQL on critical path"))) as rows, \
             patch.object(probes, "_genie_curation", AsyncMock(side_effect=AssertionError("REST on critical path"))) as curation, \
             patch.object(probes, "_resolve_genie_names_rest", AsyncMock()) as titles:
            result = await asyncio.wait_for(probes.probe_genie_agents(), 1)
        self.assertTrue(result["available"])
        self.assertEqual(result["metrics"]["enrichment_status"], "deferred")
        rows.assert_not_awaited()
        self.assertIsNone(result["drill_down"])
        curation.assert_not_awaited()
        titles.assert_not_awaited()

    async def test_stream_delivers_counts_score_before_drill_down_and_keeps_final_update(self):
        release = asyncio.Event()
        counts = {"total": 4, "active_30d": 2, "distinct_users_30d": 6, "questions_30d": 30, "recency_days": 10}

        async def count_query():
            record_query("SELECT 1 AS counts")
            return counts

        async def rows():
            await release.wait()
            record_query("SELECT 1 AS details")
            return [{"space_id": "01f1aaaa", "agent": "01f1aaaa", "type": "Standalone"}]

        with patch.object(scoring, "PROBES", {"genie_agents": probes.probe_genie_agents}), \
             patch.object(scoring, "prime_request_sources", AsyncMock()), \
             patch.object(probes, "_genie_audit_counts", side_effect=count_query), \
             patch.object(probes, "_genie_audit_rows", side_effect=rows) as drill, \
             patch.object(probes, "_resolve_genie_names_rest", AsyncMock(return_value={"01f1aaaa": "Enriched"})), \
             patch.object(probes, "_genie_curation", AsyncMock(return_value=[{"title": "Enriched", "readable": True}])):
            stream = scoring.run_assessment_stream()
            try:
                first = await asyncio.wait_for(self._next_pillar(stream), 1)
                self.assertEqual(first["pillar"]["score"], 71)
                self.assertIsNone(first["pillar"]["drill_down"])
                self.assertFalse(release.is_set())
                release.set()
                events = [event async for event in stream]
            finally:
                await stream.aclose()
        drill.assert_awaited_once()
        self.assertEqual(events[-1]["type"], "complete")
        final = events[-1]["pillars"][0]
        for key in ("score", "signals", "gaps"):
            self.assertEqual(final[key], first["pillar"][key])
        self.assertEqual(final["metrics"]["spaces"][0]["title"], "Enriched")
        self.assertEqual(final["drill_down"]["rows"][0]["agent"], "Enriched")
        self.assertEqual(final["metrics"]["enrichment_status"], "complete")
        self.assertEqual(first["pillar"]["metrics"]["spaces"], [])
        self.assertEqual(first["pillar"]["source_queries"], [{"sql": "SELECT 1 AS counts"}])
        self.assertEqual(final["source_queries"], [{"sql": "SELECT 1 AS counts"}, {"sql": "SELECT 1 AS details"}])

    async def _next_pillar(self, stream):
        async for event in stream:
            if event["type"] == "pillar":
                return event
        self.fail("stream ended before the audit score")

    async def test_failed_or_slow_deferred_drill_down_preserves_the_audit_score(self):
        for failure in ("error", "timeout"):
            with self.subTest(failure=failure):
                cancelled = asyncio.Event()

                async def rows():
                    if failure == "error":
                        raise RuntimeError("unavailable")
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()

                with patch.object(scoring, "PROBES", {"genie_agents": probes.probe_genie_agents}), \
                     patch.object(scoring, "prime_request_sources", AsyncMock()), \
                     patch.object(scoring, "_genie_enrich_timeout_seconds", lambda: 0.01), \
                     patch.object(probes, "_genie_audit_counts", AsyncMock(return_value={"total": 1, "active_30d": 1})), \
                     patch.object(probes, "_genie_audit_rows", side_effect=rows):
                    stream = scoring.run_assessment_stream()
                    try:
                        first = await asyncio.wait_for(self._next_pillar(stream), 1)
                        events = [event async for event in stream]
                    finally:
                        await stream.aclose()
                final = events[-1]["pillars"][0]
                for key in ("score", "signals", "gaps"):
                    self.assertEqual(final[key], first["pillar"][key])
                self.assertEqual((final["drill_down"] or {}).get("rows", []), [])
                if failure == "timeout":
                    self.assertTrue(cancelled.is_set())
                    self.assertEqual(final["metrics"]["enrichment_status"], "unavailable")

    async def test_enrichment_copies_rows_and_keeps_score(self):
        original = {"score": 71, "metrics": {}, "drill_down": {"rows": [
            {"space_id": "01f1aaaa", "agent": "01f1aaaa", "type": "Standalone"}]}}
        before = copy.deepcopy(original)
        with patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=original["drill_down"]["rows"])), \
             patch.object(probes, "_resolve_genie_names_rest", AsyncMock(return_value={"01f1aaaa": "Title"})), \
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

    async def test_counts_heartbeat_emits_during_sql_wait_and_stops_on_return(self):
        queue = asyncio.Queue()
        token = probes._progress_sink.set(queue)
        release = asyncio.Event()

        async def execute(*args, **kwargs):
            await release.wait()
            return [{"total": 0, "active_30d": 0}]

        task = None
        try:
            with patch.object(probes, "_GENIE_HEARTBEAT_SECONDS", 0.005), \
                 patch.object(probes, "execute_sql", side_effect=execute):
                task = asyncio.create_task(probes.probe_genie_agents())
                initial = await asyncio.wait_for(queue.get(), 1)
                heartbeat = await asyncio.wait_for(queue.get(), 1)
                self.assertEqual(initial["type"], "pillar_progress")
                self.assertEqual(heartbeat["type"], "pillar_progress")
                self.assertEqual(heartbeat["key"], "genie_agents")
                self.assertIn("Scanning 30 days", heartbeat["detail"])
                self.assertRegex(heartbeat["detail"], r"\(\d+s\)")
                self.assertFalse(task.done())
                release.set()
                await asyncio.wait_for(task, 1)
                self.assertFalse(any(t.get_name() == "genie-audit-heartbeat" for t in asyncio.all_tasks()))
                queued = queue.qsize()
                await asyncio.sleep(0.02)
                self.assertEqual(queue.qsize(), queued)
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            probes._progress_sink.reset(token)

    async def test_counts_heartbeat_is_cancelled_when_probe_is_cancelled(self):
        queue = asyncio.Queue()
        token = probes._progress_sink.set(queue)
        started = asyncio.Event()

        async def execute(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        task = None
        try:
            with patch.object(probes, "execute_sql", side_effect=execute):
                task = asyncio.create_task(probes.probe_genie_agents())
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(any(t.get_name() == "genie-audit-heartbeat" for t in asyncio.all_tasks()))
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            probes._progress_sink.reset(token)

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


class _FakeGenieWC:
    """Stands in for the SP-scoped ``WorkspaceClient`` built by ``_genie_batch``.
    ``handler(path)`` returns the response dict or raises an SDK error (401/403 →
    forbidden, 429/503 → transient)."""

    def __init__(self, handler):
        class _ApiClient:
            def do(self, method, path, query=None):
                return handler(path)

        self.api_client = _ApiClient()


class GenieBatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        probes._genie_cache.clear()
        self.addCleanup(probes._genie_cache.clear)

    async def test_client_reuse_permission_isolation_cache_expiry_and_identity(self):
        from databricks.sdk.errors import PermissionDenied

        calls = []
        status = {"01f1aaaa": 403, "01f1bbbb": 200}

        def handler(path):
            sid = path.rsplit("/", 1)[-1]
            calls.append(sid)
            if status[sid] == 403:
                raise PermissionDenied("no CAN_EDIT")
            return {"title": "Readable", "serialized_space": {}}

        builder = AsyncMock(return_value=_FakeGenieWC(handler))
        rows = [{"space_id": sid, "agent": sid} for sid in status]
        with patch.object(probes, "workspace_client", builder), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.dict(probes.os.environ, {"DATABRICKS_CLIENT_ID": "test-sp"}), \
             patch.object(probes.time, "monotonic", return_value=100) as now:
            first = await probes._genie_curation(rows)
            self.assertEqual(builder.await_count, 1)  # two agents, one SP client built per batch
            self.assertTrue(all(c.kwargs.get("force_sp") is True for c in builder.await_args_list))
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
        from databricks.sdk.errors import PermissionDenied

        blocked = {"n": False}

        def handler(path):
            if blocked["n"]:
                raise AssertionError("cache miss")
            if path.endswith("aaaa"):
                raise PermissionDenied("denied")
            return {"title": "Title"}

        with patch.object(probes, "workspace_client", AsyncMock(return_value=_FakeGenieWC(handler))), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"):
            first = await probes._resolve_genie_names_rest(["01f1aaaa", "01f1bbbb"])
            self.assertEqual(first, {"01f1bbbb": "Title"})
            self.assertEqual(len(probes._genie_cache), 2)  # ok AND forbidden cached independently
            blocked["n"] = True  # any further call would raise — proves the cache serves both
            self.assertEqual(await probes._resolve_genie_names_rest(["01f1aaaa", "01f1bbbb"]), first)

    async def test_throttle_backoff_and_transient_failures_are_not_cached(self):
        from databricks.sdk.errors import TemporarilyUnavailable, TooManyRequests

        responses = [TooManyRequests("429"), {"title": "Recovered"},
                     TemporarilyUnavailable("503"), TemporarilyUnavailable("503")]

        def handler(path):
            item = responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        with patch.object(probes, "workspace_client", AsyncMock(return_value=_FakeGenieWC(handler))), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes.asyncio, "sleep", AsyncMock()) as backoff:
            self.assertEqual(await probes._genie_space_title("01f1aaaa"), "Recovered")
            self.assertIsNone(await probes._genie_space_title("01f1bbbb"))
        self.assertEqual(backoff.await_count, 2)
        backoff.assert_awaited_with(0.5)
        self.assertEqual(len(probes._genie_cache), 1)  # only the recovered success is cached

"""SQL execution transport tests — now against the SDK statement-execution API.

Phase 5 of #60 moved ``execute_sql``/``_poll_statement``/``_cancel_statement`` off
``aiohttp`` onto ``WorkspaceClient.statement_execution`` (built by ``sdk_client`` for
the resolved OBO/SP identity). These tests mock the SDK client and assert the poll
budget, cancel-in-flight, transient-vs-authz classification, submit ``wait_timeout``
mapping, and that the OBO→SP fallback decision still reaches every identity path."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from databricks.sdk.errors import InternalError, PermissionDenied, TooManyRequests, Unauthenticated

from server import identity, sql_client


class _StmtResp:
    """Stands in for a ``StatementResponse`` — only ``.as_dict()`` is used."""

    def __init__(self, body):
        self._body = body

    def as_dict(self):
        return self._body


class _FakeStmtAPI:
    """Scriptable ``wc.statement_execution``. ``get_results`` is a list of dicts to
    return (or exceptions to raise) on successive ``get_statement`` calls; the last
    entry repeats. ``submit`` is the dict (or exception) ``execute_statement`` yields."""

    def __init__(self, get_results=None, submit=None):
        self._get_results = list(get_results or [])
        self._submit = submit if submit is not None else {"status": {"state": "SUCCEEDED"}}
        self.gets = 0
        self.cancels = []
        self.submits = []

    def execute_statement(self, **kwargs):
        self.submits.append(kwargs)
        if isinstance(self._submit, BaseException):
            raise self._submit
        return _StmtResp(self._submit)

    def get_statement(self, statement_id):
        self.gets += 1
        item = self._get_results[min(self.gets - 1, len(self._get_results) - 1)] if self._get_results \
            else {"status": {"state": "RUNNING"}}
        if isinstance(item, BaseException):
            raise item
        return _StmtResp(item)

    def cancel_execution(self, statement_id):
        self.cancels.append(statement_id)


class _FakeWC:
    def __init__(self, stmt):
        self.statement_execution = stmt


def _wc(get_results=None, submit=None):
    return _FakeWC(_FakeStmtAPI(get_results=get_results, submit=submit))


class PollBudgetTest(unittest.IsolatedAsyncioTestCase):
    async def test_times_out_after_the_budget_and_cancels_the_statement(self):
        import time
        wc = _wc(get_results=[{"status": {"state": "RUNNING"}}])
        t0 = time.monotonic()
        with self.assertRaises(sql_client.StatementTimeout):
            await sql_client._poll_statement(wc, "st-1", poll_seconds=1)
        # The budget is wall-clock time, not loop passes.
        self.assertLess(time.monotonic() - t0, 3)
        self.assertEqual(wc.statement_execution.cancels, ["st-1"])

    async def test_default_budget_is_unchanged(self):
        self.assertEqual(sql_client.DEFAULT_POLL_SECONDS, 180)  # >= the old loop's effective ~160-180 s


class CancelAndPlumbingTest(unittest.IsolatedAsyncioTestCase):
    async def test_there_is_always_a_final_status_read(self):
        wc = _wc(get_results=[{"status": {"state": "SUCCEEDED"}}])
        result = await sql_client._poll_statement(wc, "st-6", poll_seconds=0.5)
        self.assertEqual(result["status"]["state"], "SUCCEEDED")
        self.assertEqual(wc.statement_execution.gets, 1)
        self.assertEqual(wc.statement_execution.cancels, [])

    async def test_an_authz_error_on_a_status_read_is_raised_at_once(self):
        wc = _wc(get_results=[PermissionDenied("Forbidden")])
        with self.assertRaises(PermissionDenied):
            await sql_client._poll_statement(wc, "st-7", poll_seconds=30)
        self.assertEqual(wc.statement_execution.gets, 1)
        self.assertEqual(wc.statement_execution.cancels, ["st-7"])

    async def test_transient_sdk_errors_are_retried_but_401_is_not(self):
        wc = _wc(get_results=[InternalError("500"), TooManyRequests("429"),
                              {"status": {"state": "SUCCEEDED"}}])
        result = await sql_client._poll_statement(wc, "st-8", poll_seconds=10)
        self.assertEqual(result["status"]["state"], "SUCCEEDED")
        self.assertEqual(wc.statement_execution.gets, 3)

        denied = _wc(get_results=[Unauthenticated("401")])
        with self.assertRaises(Unauthenticated):
            await sql_client._poll_statement(denied, "st-9", poll_seconds=10)
        self.assertEqual(denied.statement_execution.cancels, ["st-9"])

    async def test_one_slow_status_read_is_retried_not_fatal(self):
        # First read "times out" (asyncio.TimeoutError is in the transient catch set);
        # the next says SUCCEEDED, so the statement is NOT cancelled.
        wc = _wc(get_results=[asyncio.TimeoutError(), {"status": {"state": "SUCCEEDED"}}])
        result = await sql_client._poll_statement(wc, "st-5", poll_seconds=10)
        self.assertEqual(result["status"]["state"], "SUCCEEDED")
        self.assertEqual(wc.statement_execution.cancels, [])

    async def test_submit_payload_wait_timeout(self):
        wc = _wc(submit={"status": {"state": "SUCCEEDED"},
                         "manifest": {"schema": {"columns": []}}, "result": {"data_array": []}})
        with patch.object(sql_client, "workspace_client", AsyncMock(return_value=wc)):
            for wait in (0, 3, 50, 99):
                await sql_client._execute_once("q", None, force_sp=True, wait_seconds=wait)
        sent = [s["wait_timeout"] for s in wc.statement_execution.submits]
        self.assertEqual(sent, ["0s", "5s", "50s", "50s"])
        # Submit shape preserved: INLINE / JSON_ARRAY / CONTINUE on wait-timeout.
        first = wc.statement_execution.submits[0]
        self.assertEqual(first["disposition"], sql_client.Disposition.INLINE)
        self.assertEqual(first["format"], sql_client.Format.JSON_ARRAY)
        self.assertEqual(first["on_wait_timeout"],
                         sql_client.ExecuteStatementRequestOnWaitTimeout.CONTINUE)

    async def test_typed_parameters_infer_int_double_string(self):
        items = sql_client._param_items({"a": 1, "b": 2.5, "c": "x"})
        self.assertEqual([(i.name, i.type, i.value) for i in items],
                         [("a", "INT", "1"), ("b", "DOUBLE", "2.5"), ("c", "STRING", "x")])
        self.assertIsNone(sql_client._param_items(None))

    async def test_a_finished_statement_is_not_cancelled(self):
        for state in ("SUCCEEDED", "FAILED", "CANCELED"):
            wc = _wc(get_results=[{"status": {"state": state, "error": {"message": "boom"}}}])
            try:
                await sql_client._poll_statement(wc, "st-3", poll_seconds=5)
            except Exception:
                pass
            self.assertEqual(wc.statement_execution.cancels, [], state)

    async def test_a_cancelled_task_cancels_its_statement(self):
        wc = _wc(get_results=[{"status": {"state": "RUNNING"}}])
        task = asyncio.ensure_future(sql_client._poll_statement(wc, "st-2", poll_seconds=60))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(wc.statement_execution.cancels, ["st-2"])

    async def test_poll_seconds_reaches_every_identity_path(self):
        seen = []

        async def once(query, params, force_sp, poll_seconds=0, wait_seconds=50):
            seen.append((poll_seconds, wait_seconds))
            if not force_sp:
                raise Exception("[INSUFFICIENT_PERMISSIONS] Insufficient privileges: denied")  # OBO denied -> SP
            return []

        with patch.object(sql_client, "_execute_once", AsyncMock(side_effect=once)), \
             patch.object(sql_client, "record_identity"):
            await sql_client.execute_sql("q", force_sp=True, record=False, poll_seconds=11, wait_seconds=0)
            with patch.object(identity, "get_user_token", return_value=None):
                await sql_client.execute_sql("q", record=False, poll_seconds=12, wait_seconds=0)
            with patch.object(identity, "get_user_token", return_value="t"), \
                 patch.object(identity, "_effective_force_sp", lambda: False):
                await sql_client.execute_sql("q", record=False, poll_seconds=13, wait_seconds=0)  # OBO -> SP
        self.assertEqual(seen, [(11, 0), (12, 0), (13, 0), (13, 0)])

    async def test_cancel_helper_lets_a_run_cancellation_through(self):
        class _Hanging:
            class statement_execution:
                @staticmethod
                def cancel_execution(statement_id):
                    pass

        # _cancel_statement awaits async_call(cancel) bounded by wait_for(5); a cancel of
        # the awaiting task must propagate (never swallowed), even mid-cancel.
        async def slow_cancel(fn, *a, **k):
            await asyncio.sleep(10)

        with patch.object(sql_client, "async_call", slow_cancel):
            task = asyncio.ensure_future(sql_client._cancel_statement(_Hanging(), "st-4"))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()

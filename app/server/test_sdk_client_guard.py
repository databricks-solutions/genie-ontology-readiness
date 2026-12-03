"""Tests for the CWE-532 SDK body-logging guard shared from ``sdk_client`` (#60 ph5).

``async_call_protected`` must run the SDK call off the event loop AND under
``_suppress_sdk_body_logging`` — so SQL result rows, Genie answer rows, and
credential tokens can't be DEBUG-logged by the SDK transport. The refcounted guard
itself is concurrency-safe (also exercised via the lakebase suite, which now imports
it from here)."""

import logging
import threading
import unittest

from server import sdk_client


class AsyncCallProtectedTest(unittest.IsolatedAsyncioTestCase):
    async def test_runs_off_loop_and_returns_result(self):
        main = threading.get_ident()
        where = await sdk_client.async_call_protected(lambda: threading.get_ident())
        self.assertNotEqual(where, main)  # ran in a worker thread, not the loop

    async def test_suppresses_sdk_debug_during_the_call_and_restores_after(self):
        sdk_logger = logging.getLogger("databricks.sdk")
        prev = sdk_logger.level
        self.addCleanup(sdk_logger.setLevel, prev)
        sdk_logger.setLevel(logging.DEBUG)  # body logging would be active

        def _probe():
            # Inside the guarded call the SDK transport logger must NOT be at DEBUG,
            # so a response-body log is suppressed.
            return logging.getLogger("databricks.sdk").getEffectiveLevel()

        level_during = await sdk_client.async_call_protected(_probe)
        self.assertGreaterEqual(level_during, logging.INFO)
        # Restored to the original effective level once the call returns.
        self.assertEqual(sdk_logger.level, logging.DEBUG)

    async def test_guard_restored_even_when_the_call_raises(self):
        sdk_logger = logging.getLogger("databricks.sdk")
        prev = sdk_logger.level
        self.addCleanup(sdk_logger.setLevel, prev)
        sdk_logger.setLevel(logging.DEBUG)

        def _boom():
            raise RuntimeError("sdk failed")

        with self.assertRaises(RuntimeError):
            await sdk_client.async_call_protected(_boom)
        self.assertEqual(sdk_logger.level, logging.DEBUG)  # not stranded at INFO


class SuppressGuardRefcountTest(unittest.TestCase):
    def test_overlapping_guards_lift_once_and_restore_once(self):
        sdk_logger = logging.getLogger("databricks.sdk")
        prev = sdk_logger.level
        self.addCleanup(sdk_logger.setLevel, prev)
        sdk_logger.setLevel(logging.DEBUG)

        with sdk_client._suppress_sdk_body_logging():
            self.assertGreaterEqual(sdk_logger.getEffectiveLevel(), logging.INFO)
            with sdk_client._suppress_sdk_body_logging():
                self.assertGreaterEqual(sdk_logger.getEffectiveLevel(), logging.INFO)
            # Inner exit must NOT restore while the outer guard is still active.
            self.assertGreaterEqual(sdk_logger.getEffectiveLevel(), logging.INFO)
        # Last exit restores the original level exactly.
        self.assertEqual(sdk_logger.level, logging.DEBUG)

    def test_concurrent_guards_are_threadsafe(self):
        sdk_logger = logging.getLogger("databricks.sdk")
        prev = sdk_logger.level
        self.addCleanup(sdk_logger.setLevel, prev)
        sdk_logger.setLevel(logging.DEBUG)

        n = 5
        # Every thread must be INSIDE its guarded body simultaneously (refcount == n)
        # before any exits — so this genuinely exercises concurrent refcount > 1, not a
        # sequence of non-overlapping enter/exit pairs.
        all_inside = threading.Barrier(n, timeout=5)
        seen = []
        peak = {"count": 0}
        lock = threading.Lock()

        def worker():
            with sdk_client._suppress_sdk_body_logging():
                with lock:
                    peak["count"] = max(peak["count"], sdk_client._sdk_log_state["count"])
                seen.append(sdk_logger.getEffectiveLevel())
                all_inside.wait()  # hold the guard open until all n are inside

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(seen), n)
        self.assertTrue(all(lvl >= logging.INFO for lvl in seen))
        self.assertEqual(peak["count"], n)  # all n guards were held open at once
        self.assertEqual(sdk_logger.level, logging.DEBUG)  # restored after the last exit


if __name__ == "__main__":
    unittest.main()

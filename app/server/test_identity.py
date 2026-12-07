"""Tests for the shared OBO→SP fallback orchestration (issue #60, phase 5).

``identity.run_obo_with_sp_fallback`` is the single code path both the SQL execution
and the Genie reads use. These prove it reproduces ``execute_sql``'s exact identity
decision + label timing with the defaults, and the Genie knobs
(``allow_sp_fallback`` / ``sp_unavailable``) without changing the default behavior,
and that ``is_authz_error`` classifies both SDK transport errors and the UC error-text
markers.
"""

import unittest
from unittest.mock import patch

from databricks.sdk.errors import InternalError, PermissionDenied, Unauthenticated

from server import identity
from server.identity import is_authz_error, run_obo_with_sp_fallback


class _Boom(Exception):
    pass


class IsAuthzErrorTest(unittest.TestCase):
    def test_sdk_permission_and_auth_errors_are_authz(self):
        self.assertTrue(is_authz_error(PermissionDenied("x")))
        self.assertTrue(is_authz_error(Unauthenticated("x")))

    def test_text_markers_are_authz(self):
        for msg in ("PERMISSION_DENIED: nope", "user does not have SELECT",
                    "SQL Warehouse error (403): denied", "[TABLE_OR_VIEW_NOT_FOUND] cannot be found",
                    "Catalog system does not exist", "insufficient privileges"):
            self.assertTrue(is_authz_error(Exception(msg)), msg)

    def test_non_authz_errors_are_not(self):
        self.assertFalse(is_authz_error(InternalError("boom")))
        self.assertFalse(is_authz_error(Exception("connection reset")))
        self.assertFalse(is_authz_error(TimeoutError("slow")))


class RunOboWithSpFallbackTest(unittest.IsolatedAsyncioTestCase):
    """The SQL-path defaults: allow_sp_fallback=True, sp_unavailable=None."""

    def setUp(self):
        self.labels = []
        self.calls = []
        # Snapshot of the recorded labels AT THE MOMENT each attempt was invoked,
        # keyed by force_sp — lets tests assert attribution *timing*, not just the
        # final label (forced/no-token record BEFORE the attempt; obo/fallback AFTER).
        self.labels_at_call = []

    def _attempt_factory(self, *, obo_result=None, obo_exc=None, sp_result="SP", sp_exc=None):
        async def attempt(force_sp):
            self.calls.append(force_sp)
            self.labels_at_call.append((force_sp, list(self.labels)))
            if force_sp:
                if sp_exc is not None:
                    raise sp_exc
                return sp_result
            if obo_exc is not None:
                raise obo_exc
            return obo_result
        return attempt

    async def _run(self, attempt, **kw):
        kw.setdefault("record", self.labels.append)
        return await run_obo_with_sp_fallback(attempt, **kw)

    async def test_force_sp_records_forced_call_and_runs_sp(self):
        with patch.object(identity, "_effective_force_sp", lambda: False):
            out = await self._run(self._attempt_factory(), force_sp=True)
        self.assertEqual(out, "SP")
        self.assertEqual(self.calls, [True])
        self.assertEqual(self.labels, ["sp_forced_call"])
        # Attribution TIMING: the forced label is recorded BEFORE the SP attempt runs.
        self.assertEqual(self.labels_at_call, [(True, ["sp_forced_call"])])

    async def test_force_sp_env_records_forced_env(self):
        with patch.object(identity, "_effective_force_sp", lambda: True):
            out = await self._run(self._attempt_factory())
        self.assertEqual(out, "SP")
        self.assertEqual(self.labels, ["sp_forced_env"])

    async def test_no_token_runs_sp_directly(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: None):
            out = await self._run(self._attempt_factory())
        self.assertEqual(out, "SP")
        self.assertEqual(self.calls, [True])
        self.assertEqual(self.labels, ["sp_no_token"])
        # Recorded BEFORE the SP attempt runs (so a failed forced/no-token read keeps it).
        self.assertEqual(self.labels_at_call, [(True, ["sp_no_token"])])

    async def test_obo_success_records_obo(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            out = await self._run(self._attempt_factory(obo_result="OBO"))
        self.assertEqual(out, "OBO")
        self.assertEqual(self.calls, [False])
        self.assertEqual(self.labels, ["obo"])
        # "obo" is recorded only AFTER the OBO read succeeds (nothing yet at call time).
        self.assertEqual(self.labels_at_call, [(False, [])])

    async def test_obo_authz_error_falls_back_to_sp_and_records_fallback(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            out = await self._run(self._attempt_factory(obo_exc=PermissionDenied("denied")))
        self.assertEqual(out, "SP")
        self.assertEqual(self.calls, [False, True])  # OBO then SP
        self.assertEqual(self.labels, ["sp_fallback"])  # recorded only after SP served
        # Attribution TIMING: at BOTH the OBO and the SP attempt nothing was recorded
        # yet — "sp_fallback" lands only AFTER the SP actually serves the read.
        self.assertEqual(self.labels_at_call, [(False, []), (True, [])])

    async def test_obo_non_authz_error_is_reraised_without_fallback(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            with self.assertRaises(_Boom):
                await self._run(self._attempt_factory(obo_exc=_Boom("timeout")))
        self.assertEqual(self.calls, [False])  # no SP attempt
        self.assertEqual(self.labels, [])  # nothing recorded

    async def test_obo_and_sp_both_fail_chains_sp_from_obo_and_records_nothing(self):
        obo = PermissionDenied("obo denied")
        sp = _Boom("sp broke")
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            with self.assertRaises(_Boom) as ctx:
                await self._run(self._attempt_factory(obo_exc=obo, sp_exc=sp))
        self.assertIs(ctx.exception, sp)
        self.assertIs(ctx.exception.__cause__, obo)  # OBO denial stays visible
        self.assertEqual(self.labels, [])  # served by no one → no attribution
        # Neither attempt saw a recorded label — nothing is attributed on either try.
        self.assertEqual(self.labels_at_call, [(False, []), (True, [])])

    async def test_custom_authz_predicate_is_used(self):
        # A predicate that treats nothing as authz → an OBO error is re-raised, no fallback.
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            with self.assertRaises(PermissionDenied):
                await self._run(self._attempt_factory(obo_exc=PermissionDenied("x")),
                                authz_error=lambda e: False)
        self.assertEqual(self.calls, [False])


class GenieKnobsTest(unittest.IsolatedAsyncioTestCase):
    """allow_sp_fallback=False + sp_unavailable: the Genie semantics."""

    def setUp(self):
        self.calls = []

    def _attempt(self, *, obo_exc=None, sp_result="SP"):
        async def attempt(force_sp):
            self.calls.append(force_sp)
            if not force_sp and obo_exc is not None:
                raise obo_exc
            return sp_result
        return attempt

    async def _run(self, attempt, **kw):
        return await run_obo_with_sp_fallback(
            attempt, allow_sp_fallback=False,
            sp_unavailable=lambda: _Boom("no identity"), **kw)

    async def test_no_token_and_no_fallback_raises_sp_unavailable_before_any_call(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: None):
            with self.assertRaises(_Boom):
                await self._run(self._attempt())
        self.assertEqual(self.calls, [])  # nothing attempted

    async def test_force_sp_env_with_no_fallback_raises_sp_unavailable(self):
        # Even under FORCE_SP, if the SP isn't an allowed identity here there's no one to serve.
        with patch.object(identity, "_effective_force_sp", lambda: True):
            with self.assertRaises(_Boom):
                await self._run(self._attempt())
        self.assertEqual(self.calls, [])

    async def test_obo_authz_rejection_without_fallback_raises_sp_unavailable(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            with self.assertRaises(_Boom) as ctx:
                await self._run(self._attempt(obo_exc=PermissionDenied("denied")))
        self.assertEqual(self.calls, [False])  # OBO tried, SP not allowed
        self.assertIsInstance(ctx.exception.__cause__, PermissionDenied)

    async def test_obo_success_returns_without_touching_sp(self):
        with patch.object(identity, "_effective_force_sp", lambda: False), \
             patch.object(identity, "get_user_token", lambda: "tok"):
            out = await self._run(self._attempt(obo_exc=None, sp_result="OBO"))
        self.assertEqual(out, "OBO")
        self.assertEqual(self.calls, [False])


if __name__ == "__main__":
    unittest.main()

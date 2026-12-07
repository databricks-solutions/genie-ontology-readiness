"""Per-request behavior-flag override seam (#190).

The four assessment behavior flags (``force_sp``, ``assess_uc_pages``,
``probe_genie_mcp``, ``genie_space_id``) are deploy-time defaults that a request may
override for one run/call. These lock in the contract that matters: effective =
request override -> deployed default, the override is contextvar-scoped (so it never
leaks between requests), and ``force_sp`` stays strictly under the unchanged
OBO-first / SP-fallback identity policy (no privilege escalation, no bypass of
``run_obo_with_sp_fallback``).
"""

import unittest
from unittest.mock import patch

from server import behavior_flags, config, identity


class EffectiveTest(unittest.TestCase):
    def tearDown(self):
        behavior_flags.clear_behavior_overrides()

    def test_effective_prefers_override_else_default(self):
        self.assertEqual(behavior_flags.effective(None, "default"), "default")
        self.assertEqual(behavior_flags.effective(True, False), True)
        self.assertEqual(behavior_flags.effective(False, True), False)
        self.assertEqual(behavior_flags.effective("x", "y"), "x")

    def test_unset_overrides_are_none(self):
        behavior_flags.clear_behavior_overrides()
        self.assertIsNone(behavior_flags.force_sp_override())
        self.assertIsNone(behavior_flags.assess_uc_pages_override())
        self.assertIsNone(behavior_flags.probe_genie_mcp_override())
        self.assertIsNone(behavior_flags.genie_space_id_override())

    def test_set_overrides_are_read_back(self):
        behavior_flags.set_behavior_overrides(
            force_sp=True, assess_uc_pages=True, probe_genie_mcp=False, genie_space_id="abc123")
        self.assertIs(behavior_flags.force_sp_override(), True)
        self.assertIs(behavior_flags.assess_uc_pages_override(), True)
        self.assertIs(behavior_flags.probe_genie_mcp_override(), False)
        self.assertEqual(behavior_flags.genie_space_id_override(), "abc123")

    def test_blank_genie_space_id_is_not_an_override(self):
        behavior_flags.set_behavior_overrides(genie_space_id="   ")
        self.assertIsNone(behavior_flags.genie_space_id_override())

    def test_set_overwrites_previous_call(self):
        behavior_flags.set_behavior_overrides(force_sp=True)
        # A later call with force_sp unset clears it (each request sets the whole set).
        behavior_flags.set_behavior_overrides(assess_uc_pages=True)
        self.assertIsNone(behavior_flags.force_sp_override())
        self.assertIs(behavior_flags.assess_uc_pages_override(), True)


class GetUserTokenHonorsForceSpOverrideTest(unittest.TestCase):
    """``config.get_user_token`` reports None when SP-only is effective — so every
    identity decision keyed off it (auth headers, source cache) treats the SP as the
    identity under a per-request ``force_sp`` just as under the deploy knob."""

    def tearDown(self):
        behavior_flags.clear_behavior_overrides()
        config.set_user_token(None)

    def test_override_true_hides_the_forwarded_token(self):
        with patch.object(config, "FORCE_SP", False):
            config.set_user_token("viewer-token")
            self.assertEqual(config.get_user_token(), "viewer-token")
            behavior_flags.set_behavior_overrides(force_sp=True)
            self.assertIsNone(config.get_user_token())

    def test_override_false_keeps_obo_even_if_deploy_knob_on(self):
        # A per-request force_sp=False overrides a deploy-time FORCE_SP=True for this
        # request's token visibility (effective = request -> default).
        with patch.object(config, "FORCE_SP", True):
            config.set_user_token("viewer-token")
            self.assertIsNone(config.get_user_token())
            behavior_flags.set_behavior_overrides(force_sp=False)
            self.assertEqual(config.get_user_token(), "viewer-token")


class IdentityForceSpOverrideTest(unittest.IsolatedAsyncioTestCase):
    """The per-request force_sp override routes through the SAME shared identity
    helper; it only forces SP-only mode (no OBO attempt), never a bypass."""

    def tearDown(self):
        behavior_flags.clear_behavior_overrides()
        config.set_user_token(None)

    async def test_override_true_forces_sp_only_no_obo_attempt(self):
        calls = []
        labels = []

        async def attempt(force_sp):
            calls.append(force_sp)
            return "served"

        with patch.object(identity, "FORCE_SP", False), patch.object(config, "FORCE_SP", False):
            config.set_user_token("viewer-token")  # a token IS present
            behavior_flags.set_behavior_overrides(force_sp=True)
            out = await identity.run_obo_with_sp_fallback(attempt, record=labels.append)

        self.assertEqual(out, "served")
        self.assertEqual(calls, [True])  # SP only — OBO was never attempted
        self.assertEqual(labels, ["sp_forced_call"])

    async def test_no_override_with_token_runs_obo(self):
        calls = []
        labels = []

        async def attempt(force_sp):
            calls.append(force_sp)
            return "served"

        with patch.object(identity, "FORCE_SP", False), patch.object(config, "FORCE_SP", False):
            config.set_user_token("viewer-token")
            behavior_flags.clear_behavior_overrides()
            out = await identity.run_obo_with_sp_fallback(attempt, record=labels.append)

        self.assertEqual(out, "served")
        self.assertEqual(calls, [False])  # OBO as the viewer
        self.assertEqual(labels, ["obo"])


if __name__ == "__main__":
    unittest.main()

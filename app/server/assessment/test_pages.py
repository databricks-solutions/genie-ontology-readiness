"""UC Knowledge Pages — opt-in Domains & Stewardship signal (#127).

Covers the List-API-only slice: the ``_list_pages`` transport (pagination, filter
preservation, 401/403, 404, cap/loop guards), ``_native_pages`` (SP-only identity),
``_pages_block`` (published count, domain coverage incl. zero-denominator, draft
backlog, scoring bonus, unavailable-not-zero), and the ``probe_domains`` integration
(opt-in off = unchanged; an unreadable Pages API never lowers the Domains score).
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes

HOST = "https://example.cloud.databricks.com"
PAGES_PATH = "/api/2.0/knowledge/pages"


class _Resp:
    def __init__(self, status, body=None):
        self.status, self._body = status, body or {}

    async def json(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    """aiohttp.ClientSession stand-in: answers GETs from a {path: [responses]} script,
    recording (path, params, Authorization) per call."""

    def __init__(self, script, calls):
        self.script, self.calls = script, calls

    def get(self, url, headers=None, params=None):
        path = url.split("example.cloud.databricks.com", 1)[1]
        self.calls.append((path, dict(params or {}), (headers or {}).get("Authorization")))
        queue = self.script.get(path) or [_Resp(404)]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _run_list(script, page_filter=None, headers=None):
    calls = []
    with patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Session(script, calls)):
        status, pages = asyncio.run(
            probes._list_pages(HOST, headers or {"Authorization": "Bearer sp"}, page_filter=page_filter))
    return status, pages, calls


class ListPagesTest(unittest.TestCase):
    def test_follows_next_page_token_and_preserves_the_filter(self):
        script = {PAGES_PATH: [
            _Resp(200, {"pages": [{"name": "pages/a", "state": "PUBLISHED"}], "next_page_token": "p2"}),
            _Resp(200, {"pages": [{"name": "pages/b", "state": "DRAFT"}]}),
        ]}
        status, pages, calls = _run_list(script, page_filter='state = "PUBLISHED"')
        self.assertEqual(status, "ok")
        self.assertEqual([p["name"] for p in pages], ["pages/a", "pages/b"])
        self.assertEqual(len(calls), 2)
        # The filter is preserved across every page; page 2 carries the token.
        self.assertEqual(calls[0][1].get("filter"), 'state = "PUBLISHED"')
        self.assertEqual(calls[1][1].get("filter"), 'state = "PUBLISHED"')
        self.assertEqual(calls[1][1].get("page_token"), "p2")
        self.assertEqual(calls[0][1].get("page_size"), "100")

    def test_successful_empty_inventory_is_ok_not_error(self):
        status, pages, _ = _run_list({PAGES_PATH: [_Resp(200, {"pages": []})]})
        self.assertEqual((status, pages), ("ok", []))

    def test_403_is_forbidden(self):
        status, pages, calls = _run_list({PAGES_PATH: [_Resp(403)]})
        self.assertEqual((status, pages), ("forbidden", []))
        self.assertEqual(len(calls), 1)

    def test_404_is_not_found(self):
        self.assertEqual(_run_list({PAGES_PATH: [_Resp(404)]})[0], "not_found")

    def test_other_status_is_unavailable(self):
        self.assertEqual(_run_list({PAGES_PATH: [_Resp(500)]})[0], "unavailable")

    def test_malformed_body_is_unavailable(self):
        class _Bad(_Resp):
            async def json(self):
                raise ValueError("not json")

        self.assertEqual(_run_list({PAGES_PATH: [_Bad(200)]})[0], "unavailable")

    def test_structurally_malformed_200s_are_unavailable_not_a_false_zero(self):
        # A 200 whose body is structurally wrong is an INCOMPLETE/garbled read, never a
        # genuine empty inventory — so it must classify as unavailable (not ok, []).
        pub = {"state": "PUBLISHED"}
        for body in (
            {"pages": None},                       # null `pages` (present but null)
            {"foo": "bar"},                        # `pages` key missing entirely
            {"pages": False},                      # non-list `pages`
            {"pages": 7},                          # non-list `pages`
            {"pages": [None]},                     # null item
            {"pages": ["nope"]},                   # non-dict item
            {"pages": [{"state": 7}]},             # wrong-typed state
            {"pages": [{"name": "pages/a"}]},      # item missing the required `state`
            {"pages": [{"state": "PUBLISHED", "domain": 5}]},     # wrong-typed domain
            {"pages": [{"state": "PUBLISHED", "domain": None}]},  # present-but-null domain
            {"pages": [pub], "next_page_token": 99},      # non-string token (truthy)
            {"pages": [pub], "next_page_token": False},   # non-string FALSEY token
            {"pages": [pub], "next_page_token": 0},        # non-string falsey token
            {"pages": [pub], "next_page_token": []},       # non-string falsey token
            {"pages": [pub], "next_page_token": {}},       # non-string falsey token
        ):
            status, pages, _ = _run_list({PAGES_PATH: [_Resp(200, body)]})
            self.assertEqual((status, pages), ("unavailable", []), f"body={body!r}")

    def test_empty_string_token_legitimately_ends_pagination(self):
        # "" is a genuine end-of-pages marker (not a malformed token) -> ok.
        status, pages, _ = _run_list(
            {PAGES_PATH: [_Resp(200, {"pages": [{"state": "PUBLISHED"}], "next_page_token": ""})]})
        self.assertEqual((status, len(pages)), ("ok", 1))

    def test_non_string_token_on_a_LATER_page_is_unavailable(self):
        # Per-page validation: the first page is fine, a later page's non-string token
        # must still be caught (not read as "no more pages").
        script = {PAGES_PATH: [
            _Resp(200, {"pages": [{"state": "PUBLISHED"}], "next_page_token": "p2"}),
            _Resp(200, {"pages": [{"state": "DRAFT"}], "next_page_token": 0}),
        ]}
        status, pages, calls = _run_list(script)
        self.assertEqual((status, pages), ("unavailable", []))
        self.assertEqual(len(calls), 2)  # it did fetch page 2 before rejecting its token

    def test_non_dict_payload_is_unavailable(self):
        # A top-level JSON array (not an object) is malformed -> unavailable.
        self.assertEqual(_run_list({PAGES_PATH: [_Resp(200, ["pages/a"])]})[0], "unavailable")

    def test_repeated_token_does_not_loop_forever(self):
        # A server that keeps handing back the SAME token must not spin: bail as unavailable.
        calls = []

        class _Loop:
            def get(self, url, headers=None, params=None):
                calls.append(dict(params or {}))
                return _Resp(200, {"pages": [{"name": "x", "state": "PUBLISHED"}], "next_page_token": "same"})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Loop()):
            status, pages = asyncio.run(probes._list_pages(HOST, {"Authorization": "Bearer sp"}))
        self.assertEqual(status, "unavailable")
        self.assertLessEqual(len(calls), probes._PAGES_MAX_PAGES)

    def test_pagination_cap_never_returns_a_partial_count(self):
        # A server that always advances to a NEW token: we stop at the cap and report
        # the read as incomplete (unavailable), never a partial "ok" count.
        calls = []

        class _Endless:
            def get(self, url, headers=None, params=None):
                calls.append(1)
                return _Resp(200, {"pages": [{"name": f"p{len(calls)}", "state": "PUBLISHED"}],
                                   "next_page_token": f"t{len(calls)}"})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Endless()):
            status, _ = asyncio.run(probes._list_pages(HOST, {"Authorization": "Bearer sp"}))
        self.assertEqual(status, "unavailable")
        self.assertEqual(len(calls), probes._PAGES_MAX_PAGES)


def _run_native(script):
    calls, forced = [], []
    headers = lambda force_sp=False: (forced.append(force_sp) or {"Authorization": "Bearer sp"})
    with patch.object(probes, "get_workspace_host", return_value=HOST), \
         patch.object(probes, "get_auth_headers", side_effect=headers), \
         patch.object(probes, "record_identity", side_effect=lambda m: calls.append(m)), \
         patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Session(script, [])):
        res = asyncio.run(probes._native_pages())
    return res, calls, forced


class NativePagesTest(unittest.TestCase):
    def test_lists_as_the_service_principal_and_records_identity(self):
        res, identities, forced = _run_native(
            {PAGES_PATH: [_Resp(200, {"pages": [{"name": "pages/a", "state": "PUBLISHED"}]})]})
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(res["pages"]), 1)
        self.assertEqual(identities, ["sp_forced_call"])  # honest SP record for a force_sp read
        self.assertIn(True, forced)  # get_auth_headers(force_sp=True)

    def test_forbidden_records_no_identity(self):
        res, identities, _ = _run_native({PAGES_PATH: [_Resp(403)]})
        self.assertEqual(res, {"status": "forbidden"})
        self.assertEqual(identities, [])

    def test_missing_host_is_unavailable(self):
        with patch.object(probes, "get_workspace_host", return_value=""), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer sp"}):
            self.assertEqual(asyncio.run(probes._native_pages()), {"status": "unavailable"})


# Published Discover domains (as probe_domains computes them): top-level 1 & 3; 2 is a
# subdomain of 1. The coverage denominator is the top-level set {1, 3}.
PUBLISHED = [
    {"domain_id": "1", "tag_key": "Finance"},
    {"domain_id": "2", "tag_key": "Finance/Tax", "parent_domain_id": "1"},
    {"domain_id": "3", "tag_key": "Sales"},
]
TOP_LEVEL = [PUBLISHED[0], PUBLISHED[2]]
MAX_BONUS = probes._PAGES_PRESENCE_POINTS + probes._PAGES_COVERAGE_POINTS


def _block(api_result, published=PUBLISHED, top_level=TOP_LEVEL):
    with patch.object(probes, "_native_pages", AsyncMock(return_value=api_result)):
        return asyncio.run(probes._pages_block(published, top_level))


class PagesBlockTest(unittest.TestCase):
    def test_full_coverage_counts_subdomain_pages_against_the_top_level_parent(self):
        # A Page in subdomain 2 rolls up to top-level 1; a Page in 3 covers 3. Both
        # top-level domains covered -> 100%. One draft among three pages -> 33.3%.
        pages = [{"domain": "domains/2", "state": "PUBLISHED"},
                 {"domain": "domains/3", "state": "PUBLISHED"},
                 {"domain": "domains/1", "state": "DRAFT"}]
        res = _block({"status": "ok", "pages": pages})
        m = res["metrics"]
        self.assertEqual((m["published_pages"], m["total_pages"], m["draft_pages"]), (2, 3, 1))
        self.assertEqual(m["pages_domain_coverage_pct"], 100.0)
        self.assertEqual(m["domains_with_a_page"], 2)
        self.assertEqual(m["pages_draft_ratio_pct"], 33.3)
        self.assertEqual(res["bonus"], MAX_BONUS)  # presence + full coverage
        self.assertEqual(res["gaps"], [])
        labels = [s["label"] for s in res["signals"]]
        self.assertEqual(labels, ["Published Pages", "Domains with a Page", "Pages in draft"])

    def test_partial_coverage_scales_the_bonus_and_emits_a_coverage_gap(self):
        # Three top-level domains (1, 3, 4); only 1 is covered (via subdomain 2) -> 33.3%,
        # which is below the 50% threshold, so a coverage gap is emitted.
        published = PUBLISHED + [{"domain_id": "4", "tag_key": "Ops"}]
        top_level = TOP_LEVEL + [{"domain_id": "4", "tag_key": "Ops"}]
        res = _block({"status": "ok", "pages": [{"domain": "domains/2", "state": "PUBLISHED"}]},
                     published=published, top_level=top_level)
        self.assertEqual(res["metrics"]["pages_domain_coverage_pct"], 33.3)
        self.assertAlmostEqual(res["bonus"],
                               probes._PAGES_PRESENCE_POINTS + probes._PAGES_COVERAGE_POINTS * (1 / 3))
        self.assertTrue(any("33.3% of top-level domains" in g for g in res["gaps"]))

    def test_zero_denominator_is_not_available_not_zero(self):
        # No top-level domains -> coverage is N/A (None), NOT 0%, and no coverage signal.
        res = _block({"status": "ok", "pages": [{"domain": "domains/9", "state": "PUBLISHED"}]},
                     published=[], top_level=[])
        self.assertIsNone(res["metrics"]["pages_domain_coverage_pct"])
        self.assertNotIn("Domains with a Page", [s["label"] for s in res["signals"]])
        self.assertEqual(res["bonus"], probes._PAGES_PRESENCE_POINTS)  # presence only; no coverage component

    def test_successful_empty_inventory_is_a_genuine_zero_with_a_presence_gap(self):
        res = _block({"status": "ok", "pages": []})
        self.assertEqual(res["metrics"]["published_pages"], 0)
        self.assertEqual(res["bonus"], 0.0)
        self.assertTrue(any("No published UC Pages" in g for g in res["gaps"]))
        self.assertEqual(res["metrics"]["pages_api"], "ok")

    def test_forbidden_is_unavailable_with_a_manage_discover_message_not_a_zero(self):
        res = _block({"status": "forbidden"})
        self.assertEqual(res["bonus"], 0.0)
        self.assertEqual(res["signals"], [])
        self.assertEqual(res["gaps"], [])  # not a confident zero / readiness gap
        self.assertIn("MANAGE DISCOVER", res["note"])
        self.assertEqual(res["metrics"], {"pages_api": "forbidden"})

    def test_not_found_is_api_unavailable(self):
        res = _block({"status": "not_found"})
        self.assertEqual(res["bonus"], 0.0)
        self.assertIn("isn't available", res["note"])
        self.assertEqual(res["metrics"]["pages_api"], "not_found")

    def test_unavailable_is_not_scored(self):
        res = _block({"status": "unavailable"})
        self.assertEqual(res["bonus"], 0.0)
        self.assertEqual(res["metrics"]["pages_api"], "unavailable")

    def test_malformed_items_in_an_ok_payload_downgrade_without_raising(self):
        # Defence in depth: even if a garbled item somehow reaches the block as "ok"
        # (bypassing _list_pages validation), processing must NOT raise — any exception
        # downgrades to unavailable with bonus 0, so the Domains score is preserved.
        for pages in ([None], ["nope"], [{"state": 7}]):
            res = _block({"status": "ok", "pages": pages})
            self.assertEqual(res["bonus"], 0.0, f"pages={pages!r}")
            self.assertEqual(res["metrics"], {"pages_api": "unavailable"})
            self.assertEqual(res["gaps"], [])  # never a false 'no published Pages' zero
            self.assertEqual(res["signals"], [])


# --- probe_domains integration -------------------------------------------------
SOURCES = {"system_ok": True, "catalogs": ["cp"], "schemas": None}
DOMAINS_API = {"status": "ok", "domains": [
    {"domain_id": "1", "tag_key": "CarePortal"},
    {"domain_id": "2", "tag_key": "Finance"},
    {"domain_id": "3", "tag_key": "CarePortal/Referrals", "parent_domain_id": "1"}]}
USED = [{"used_domains": "1", "assignments": "49"}]


def _run_probe(pages_on, native_pages, scalar=5):
    async def run_sql(sql, **kw):
        return USED if "used_domains" in sql else []
    native = AsyncMock(return_value=native_pages) if native_pages is not None else AsyncMock()
    with patch.object(probes, "_assess_uc_pages", lambda: pages_on), \
         patch.object(probes, "_native_domains", AsyncMock(return_value=DOMAINS_API)), \
         patch.object(probes, "_native_pages", native), \
         patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
         patch.object(probes, "get_catalog_scope", return_value=None), \
         patch.object(probes, "execute_sql", side_effect=run_sql), \
         patch.object(probes, "_scalar", AsyncMock(return_value=scalar)):
        return asyncio.run(probes.probe_domains()), native


def _run_probe_http(pages_on, script, scalar=5):
    """Run probe_domains through the REAL Pages chain (_native_pages -> _list_pages ->
    HTTP), so a malformed 200 body exercises the actual transport/validation path."""
    async def run_sql(sql, **kw):
        return USED if "used_domains" in sql else []
    with patch.object(probes, "_assess_uc_pages", lambda: pages_on), \
         patch.object(probes, "_native_domains", AsyncMock(return_value=DOMAINS_API)), \
         patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
         patch.object(probes, "get_catalog_scope", return_value=None), \
         patch.object(probes, "execute_sql", side_effect=run_sql), \
         patch.object(probes, "_scalar", AsyncMock(return_value=scalar)), \
         patch.object(probes, "get_workspace_host", return_value=HOST), \
         patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer sp"}), \
         patch.object(probes, "record_identity"), \
         patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Session(script, [])):
        return asyncio.run(probes.probe_domains())


class ProbeDomainsPagesTest(unittest.TestCase):
    def _baseline_score(self):
        res, native = _run_probe(False, {"status": "ok", "pages": []})
        native.assert_not_awaited()  # opt-in OFF: the Pages API is never called
        # Complete-output check: nothing Pages-related leaks into the Domains output.
        self.assertFalse([k for k in res["metrics"] if k.startswith("pages") or k == "domains_with_a_page"])
        self.assertFalse([s for s in res["signals"] if "Page" in s["label"]])
        self.assertFalse([g for g in res["gaps"] if "Page" in g])
        self.assertNotIn("Pages", res.get("note", ""))
        return res["score"]

    def test_opt_in_off_is_unchanged(self):
        # Baseline: distinct_domains=2 (+16), stewarded>0 (+20), +40 base = 76.
        self.assertEqual(self._baseline_score(), 40 + 40 * 2 / 5 + 20)

    def test_malformed_200_body_preserves_the_baseline_and_returns(self):
        # Through the full HTTP chain: a structurally malformed 200 must classify as
        # unavailable (not a false zero), keep the Domains score at the opt-in-off
        # baseline, and let probe_domains return normally (never raise).
        baseline = self._baseline_score()
        for body in ({"pages": False}, {"pages": None}, {"pages": [None]},
                     {"pages": [{"state": 7}]}, {"pages": [{"name": "pages/a"}]},
                     {"pages": [{"state": "PUBLISHED", "domain": None}]},
                     {"pages": [{"state": "PUBLISHED"}], "next_page_token": 0}):
            res = _run_probe_http(True, {PAGES_PATH: [_Resp(200, body)]})
            self.assertEqual(res["score"], baseline, f"body={body!r}")
            self.assertEqual(res["metrics"]["pages_api"], "unavailable")
            self.assertFalse(any(s["label"] == "Published Pages" for s in res["signals"]))
            self.assertFalse(any("No published UC Pages" in g for g in res["gaps"]))

    def test_unreadable_pages_never_lowers_the_domains_score(self):
        baseline = self._baseline_score()
        for status in ("forbidden", "not_found", "unavailable"):
            res, _ = _run_probe(True, {"status": status})
            self.assertEqual(res["score"], baseline, f"{status} must not change the score")
            self.assertEqual(res["metrics"]["pages_api"], status)
            self.assertFalse(any("Published Pages" == s["label"] for s in res["signals"]))
        # The 403 path carries an actionable MANAGE DISCOVER message in the note.
        res, _ = _run_probe(True, {"status": "forbidden"})
        self.assertIn("MANAGE DISCOVER", res["note"])

    def test_readable_pages_add_signals_and_can_only_raise_the_score(self):
        baseline = self._baseline_score()
        pages = [{"domain": "domains/2", "state": "PUBLISHED"},  # domain 2 = top-level Finance
                 {"domain": "domains/2b", "state": "DRAFT"}]
        res, native = _run_probe(True, {"status": "ok", "pages": pages})
        native.assert_awaited()
        self.assertGreater(res["score"], baseline)
        self.assertLessEqual(res["score"], 100.0)
        self.assertEqual(res["metrics"]["published_pages"], 1)
        self.assertIn("Published Pages", [s["label"] for s in res["signals"]])

    def test_empty_inventory_adds_a_presence_gap_without_changing_the_score(self):
        baseline = self._baseline_score()
        res, _ = _run_probe(True, {"status": "ok", "pages": []})
        self.assertEqual(res["score"], baseline)  # zero published pages -> no bonus
        self.assertTrue(any("No published UC Pages" in g for g in res["gaps"]))


if __name__ == "__main__":
    unittest.main()

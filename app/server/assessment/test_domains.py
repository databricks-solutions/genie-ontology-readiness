"""Domains & stewardship probe: Discover domains (Domains API + `Domain/Subdomain` governed tags)."""
import asyncio
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes

SOURCES = {"system_ok": True, "catalogs": ["cp"], "schemas": None}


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
    """aiohttp.ClientSession stand-in: answers GETs from a {path: [responses]} script."""

    def __init__(self, script, calls):
        self.script, self.calls = script, calls

    def get(self, url, headers=None, params=None):
        path = url.split("example.cloud.databricks.com", 1)[1]
        self.calls.append((path, dict(params or {})))
        queue = self.script.get(path) or [_Resp(404)]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _run_native(script):
    calls = []
    with patch.object(probes, "get_workspace_host", return_value="https://example.cloud.databricks.com"), \
         patch.object(probes, "get_auth_headers", return_value={"Authorization": "Bearer x"}), \
         patch.object(probes, "record_rest_identity"), \
         patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _Session(script, calls)):
        return asyncio.run(probes._native_domains()), calls


class NativeDomainsTest(unittest.TestCase):
    def test_lists_domains_across_pages(self):
        script = {"/api/2.0/domains": [
            _Resp(200, {"domains": [{"domain_id": "1", "tag_key": "CarePortal"}], "next_page_token": "p2"}),
            _Resp(200, {"domains": [{"domain_id": "2", "tag_key": "CarePortal/Referrals", "parent_domain_id": "1"}]}),
        ]}
        res, calls = _run_native(script)
        self.assertEqual(res["status"], "ok")
        self.assertEqual([d["tag_key"] for d in res["domains"]], ["CarePortal", "CarePortal/Referrals"])
        self.assertEqual(calls[1][1].get("page_token"), "p2")

    def test_forbidden_means_missing_manage_discover(self):
        res, calls = _run_native({"/api/2.0/domains": [_Resp(403)], "/api/discover/v1/domains": [_Resp(403)]})
        self.assertEqual(res, {"status": "forbidden"})
        self.assertEqual(len(calls), 1)  # the alternate path won't answer the same identity differently

    def test_missing_endpoint_is_unavailable(self):
        res, calls = _run_native({})
        self.assertEqual(res, {"status": "unavailable"})
        self.assertEqual([c[0] for c in calls], ["/api/2.0/domains", "/api/discover/v1/domains"])

    def test_alternate_path_is_used(self):
        res, _ = _run_native({"/api/discover/v1/domains": [_Resp(200, {"domains": [{"tag_key": "Finance"}]})]})
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(res["domains"]), 1)


class _AuthSession(_Session):
    """Refuses the viewer token (403) and answers the SP token, like the Domains API with an
    `sql`-scoped OBO token."""

    sp_status = 200

    def get(self, url, headers=None, params=None):
        self.calls.append((url.split("example.cloud.databricks.com", 1)[1], (headers or {}).get("Authorization")))
        if (headers or {}).get("Authorization") == "Bearer viewer" or self.sp_status != 200:
            return _Resp(403 if (headers or {}).get("Authorization") == "Bearer viewer" else self.sp_status)
        return _Resp(200, {"domains": [{"domain_id": "1", "tag_key": "Finance"}]})


def _run_native_obo(user_token, sp_status=200, sp_token="sp"):
    calls, identities = [], []
    _AuthSession.sp_status = sp_status
    headers = lambda force_sp=False: {"Authorization": f"Bearer {sp_token}" if force_sp or not user_token
                                      else "Bearer viewer"}
    with patch.object(probes, "get_workspace_host", return_value="https://example.cloud.databricks.com"), \
         patch.object(probes, "get_auth_headers", side_effect=headers), \
         patch.object(probes, "get_user_token", return_value=user_token), \
         patch.object(probes, "record_rest_identity", side_effect=lambda: identities.append("rest")), \
         patch.object(probes, "record_identity", side_effect=identities.append), \
         patch.object(probes.aiohttp, "ClientSession", side_effect=lambda **kw: _AuthSession({}, calls)):
        return asyncio.run(probes._native_domains()), calls, identities


class NativeDomainsIdentityTest(unittest.TestCase):
    def test_refused_viewer_token_retries_as_the_sp(self):
        res, calls, identities = _run_native_obo("viewer")
        self.assertEqual(res["status"], "ok")
        self.assertEqual([c[1] for c in calls], ["Bearer viewer", "Bearer sp"])  # one 403 per identity
        self.assertEqual(identities, ["sp_fallback"])

    def test_sp_refused_too_is_forbidden(self):
        res, calls, identities = _run_native_obo("viewer", sp_status=403)
        self.assertEqual(res, {"status": "forbidden"})
        self.assertEqual([c[1] for c in calls], ["Bearer viewer", "Bearer sp"])
        self.assertEqual(identities, [])

    def test_no_retry_when_the_sp_token_is_the_viewer_token(self):
        res, calls, _ = _run_native_obo("viewer", sp_token="viewer")
        self.assertEqual(res, {"status": "forbidden"})
        self.assertEqual([c[1] for c in calls], ["Bearer viewer"])

    def test_sp_only_does_not_retry(self):
        res, calls, identities = _run_native_obo(None)
        self.assertEqual(res["status"], "ok")
        self.assertEqual([c[1] for c in calls], ["Bearer sp"])
        self.assertEqual(identities, ["rest"])


class DomainTagSqlTest(unittest.TestCase):
    def test_keys_are_matched_case_insensitively(self):
        pred, label = probes._domain_tag_sql(["CarePortal", "CarePortal/Referrals"])
        self.assertIn("'careportal'", pred)
        self.assertIn("'careportal/referrals'", pred)
        self.assertNotIn("'domain'", pred)  # no legacy `domain`-style keys
        self.assertEqual(label, "split(tag_name, '/')[0]")

    def test_no_domains_matches_nothing(self):
        self.assertEqual(probes._domain_tag_sql([])[0], "FALSE")


def _fake_sql(rows_by_marker):
    """execute_sql stand-in: the first marker found in the statement picks the rows."""
    statements = []

    async def run(sql, **kw):
        statements.append(sql)
        for marker, rows in rows_by_marker:
            if marker in sql:
                return rows
        return []
    return run, statements


def _run_probe(api, rows_by_marker, scalar=5, scope=None, sources=SOURCES):
    run, statements = _fake_sql(rows_by_marker)
    with patch.object(probes, "_native_domains", AsyncMock(return_value=api)), \
         patch.object(probes, "_resolve_sources", AsyncMock(return_value=sources)), \
         patch.object(probes, "get_catalog_scope", return_value=scope), \
         patch.object(probes, "execute_sql", side_effect=run), \
         patch.object(probes, "_scalar", AsyncMock(return_value=scalar)):
        return asyncio.run(probes.probe_domains()), statements


API = {"status": "ok", "domains": [
    {"domain_id": "1", "tag_key": "CarePortal"},
    {"domain_id": "2", "tag_key": "Finance"},
    {"domain_id": "3", "tag_key": "CarePortal/Referrals", "parent_domain_id": "1"},
    {"domain_id": "4", "tag_key": "Sales", "effective_draft": True},
    {"domain_id": "5", "tag_key": "Finance/Audit", "parent_domain_id": "2", "effective_draft": True}]}
USED = ("used_domains", [{"used_domains": "1", "assignments": "49"}])


class ProbeDomainsTest(unittest.TestCase):
    def test_without_the_api_the_pillar_is_left_out_of_the_score(self):
        for status, reason in (("forbidden", "insufficient_permission"), ("unavailable", "not_enabled")):
            res, statements = _run_probe({"status": status}, [USED])
            self.assertFalse(res["available"])
            self.assertTrue(res["score_excluded"])
            self.assertEqual(res["unavailable_reason"], reason)
            self.assertEqual(statements, [])  # no tag-based guess
            self.assertIn("aren't guessed from governed tags", res["note"])
            self.assertTrue(res["score_excluded_reason"])
        self.assertIn("MANAGE DISCOVER", _run_probe({"status": "forbidden"}, [])[0]["note"])

    def test_account_published_domains_drive_the_count(self):
        res, statements = _run_probe(API, [USED])
        m = res["metrics"]
        self.assertEqual((m["distinct_domains"], m["subdomains"], m["draft_domains"]), (2, 1, 2))
        self.assertEqual((m["used_domains"], m["domain_tag_assignments"]), (1, 49))
        self.assertEqual(res["score"], 40 + 40 * 2 / 5 + 20)
        used = next(s for s in statements if "used_domains" in s)
        self.assertIn("'careportal/referrals'", used)
        self.assertNotIn("'sales'", used)  # a draft domain's tags don't count
        self.assertNotIn("'finance/audit'", used)
        self.assertIn("catalog_tags", used)  # catalogs belong to domains too

    def test_scoped_run_keeps_the_account_count_and_scores_coverage_separately(self):
        res, _ = _run_probe(API, [("used_domains", [{"used_domains": "0", "assignments": "0"}])],
                            scalar=0, scope=["cp"])
        self.assertEqual(res["metrics"]["distinct_domains"], 2)  # account-wide, same as unscoped
        self.assertEqual(res["metrics"]["used_domains"], 0)
        self.assertEqual(res["score"], 40 + 40 * 2 / 5)
        self.assertTrue(any("None of the account's published domains" in g for g in res["gaps"]))

    def test_tables_inherit_their_schema_and_catalog_domain(self):
        calls = []
        with patch.object(probes, "_native_domains", AsyncMock(return_value=API)), \
             patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
             patch.object(probes, "execute_sql", side_effect=_fake_sql([USED])[0]), \
             patch.object(probes, "_scalar", AsyncMock(side_effect=lambda q, **k: calls.append(q) or 3)):
            res = asyncio.run(probes.probe_domains())
        q = next(c for c in calls if "table_catalog IN (SELECT catalog_name" in c)
        self.assertIn("(table_catalog, table_schema) IN (SELECT catalog_name, schema_name", q)
        self.assertEqual(res["metrics"]["domain_tagged_assets"], 3)

    def test_falls_back_when_catalog_tags_are_unreadable(self):
        async def run(sql, **kw):
            if "used_domains" in sql and "catalog_tags" in sql:
                raise RuntimeError("catalog_tags not readable")
            return USED[1] if "used_domains" in sql else []
        with patch.object(probes, "_native_domains", AsyncMock(return_value=API)), \
             patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
             patch.object(probes, "execute_sql", side_effect=run), \
             patch.object(probes, "_scalar", AsyncMock(return_value=5)):
            res = asyncio.run(probes.probe_domains())
        self.assertTrue(res["available"])
        self.assertEqual(res["metrics"]["used_domains"], 1)

    def test_api_count_only_when_tags_are_unreadable(self):
        no_catalogs = {"system_ok": False, "catalogs": [], "schemas": None}
        for scope in (None, ["cp"]):
            res, _ = _run_probe(API, [], sources=no_catalogs, scope=scope)
            self.assertTrue(res["available"])
            self.assertEqual(res["score"], 40 + 40 * 2 / 5)
            self.assertEqual(res["metrics"]["distinct_domains"], 2)

    def test_certified_resolves_inherited_tags(self):
        """The certified count now resolves table→schema→catalog inheritance (#152):
        it counts tables, LEFT JOINs the pre-aggregated tag sources, and tests the
        nearest value after COALESCE, degrading down a 3-step ladder."""
        calls = []
        with patch.object(probes, "_native_domains", AsyncMock(return_value=API)), \
             patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
             patch.object(probes, "execute_sql", side_effect=_fake_sql([USED])[0]), \
             patch.object(probes, "_scalar", AsyncMock(side_effect=lambda q, **k: calls.append(q) or 7)):
            res = asyncio.run(probes.probe_domains())
        cert_q = next(c for c in calls if "_cert_t" in c and "COUNT(*)" in c)
        self.assertIn("LEFT JOIN _cert_s", cert_q)   # schema-level inheritance
        self.assertIn("LEFT JOIN _cert_c", cert_q)   # catalog-level inheritance
        self.assertIn("COALESCE(_cert_t.v, _cert_s.v, _cert_c.v) = 'certified'", cert_q)
        self.assertEqual(res["metrics"]["certified_assets"], 7)  # first ladder rung wins

    def test_certified_degrades_to_zero_when_tag_reads_fail(self):
        """When every certification read raises, the count degrades to 0 without
        crashing the pillar (graceful degradation, like the rest of the probe)."""
        async def scalar(q, **k):
            if "_cert_t" in q:
                raise RuntimeError("tags not readable")
            return 0
        with patch.object(probes, "_native_domains", AsyncMock(return_value=API)), \
             patch.object(probes, "_resolve_sources", AsyncMock(return_value=SOURCES)), \
             patch.object(probes, "execute_sql", side_effect=_fake_sql([USED])[0]), \
             patch.object(probes, "_scalar", AsyncMock(side_effect=scalar)):
            res = asyncio.run(probes.probe_domains())
        self.assertTrue(res["available"])
        self.assertEqual(res["metrics"]["certified_assets"], 0)
        self.assertTrue(any("No certified assets found" in g for g in res["gaps"]))


class CertifiedInheritanceSqlTest(unittest.TestCase):
    """Runs the App's actual certified-count SQL against in-memory SQLite so the test
    checks inheritance/override *semantics*, not just query shape (#152).

    UC applies a tag set on a catalog or schema to every object beneath it, and the
    most specific assignment wins. A table is certified when its nearest
    system.certification_status (table, else schema, else catalog) is 'certified';
    a table-level 'deprecated' overrides an inherited 'certified'.
    """

    # (catalog, schema, table) — the assessed table footprint.
    _TABLES = [
        ("cat1", "sch_a", "t_direct_cert"),       # table-level certified
        ("cat1", "sch_a", "t_direct_dep"),        # table-level deprecated
        ("cat1", "sch_a", "t_inherit"),           # untagged; schema sch_a is certified
        ("cat1", "sch_a", "t_override_dep"),      # table 'deprecated' overrides schema 'certified'
        ("cat1", "sch_a", "t_two_keys"),          # carries BOTH cert key forms, certified
        ("cat1", "sch_b", "t_plain"),             # no certification anywhere
        ("cat2", "sch_d", "t_cat_inherit"),       # untagged; catalog cat2 is certified
        ("cat2", "sch_c", "t_schema_dep"),        # schema 'deprecated' overrides catalog 'certified'
        ("cat1", "information_schema", "tables"),  # excluded by the schema predicate
    ]
    _TABLE_TAGS = [
        ("cat1", "sch_a", "t_direct_cert", "system.certification_status", "certified"),
        ("cat1", "sch_a", "t_direct_dep", "system.certification_status", "deprecated"),
        ("cat1", "sch_a", "t_override_dep", "certification_status", "deprecated"),
        ("cat1", "sch_a", "t_two_keys", "system.certification_status", "certified"),
        ("cat1", "sch_a", "t_two_keys", "certification_status", "certified"),
        ("cat1", "sch_a", "t_direct_cert", "pii", "true"),  # unrelated tag is ignored
    ]
    _SCHEMA_TAGS = [
        ("cat1", "sch_a", "system.certification_status", "certified"),
        ("cat2", "sch_c", "system.certification_status", "deprecated"),
    ]
    _CATALOG_TAGS = [
        ("cat2", "system.certification_status", "certified"),
    ]

    def _run(self, *, st, ct):
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE tables (table_catalog, table_schema, table_name)")
        con.executemany("INSERT INTO tables VALUES (?, ?, ?)", self._TABLES)
        con.execute("CREATE TABLE table_tags (catalog_name, schema_name, table_name, tag_name, tag_value)")
        con.executemany("INSERT INTO table_tags VALUES (?, ?, ?, ?, ?)", self._TABLE_TAGS)
        con.execute("CREATE TABLE schema_tags (catalog_name, schema_name, tag_name, tag_value)")
        con.executemany("INSERT INTO schema_tags VALUES (?, ?, ?, ?)", self._SCHEMA_TAGS)
        con.execute("CREATE TABLE catalog_tags (catalog_name, tag_name, tag_value)")
        con.executemany("INSERT INTO catalog_tags VALUES (?, ?, ?)", self._CATALOG_TAGS)
        cert_keys = ", ".join(probes.quote_literal(k) for k in probes._CERT_TAG_KEYS)
        sql = probes.certified_tables_sql(
            "tables AS _t", "table_tags", cert_keys,
            probes.schema_predicate(None, "table_schema"), st=st, ct=ct)
        return con.execute(sql).fetchone()[0]

    def test_full_inheritance_counts_table_schema_and_catalog(self):
        # direct_cert, two_keys (table), inherit (schema), cat_inherit (catalog) = 4.
        # Overrides excluded: direct_dep, override_dep (table dep > schema cert),
        # schema_dep (schema dep > catalog cert). t_plain and information_schema excluded.
        self.assertEqual(self._run(st="schema_tags", ct="catalog_tags"), 4)

    def test_without_catalog_tags_drops_only_catalog_inheritance(self):
        # Same as full, minus the catalog-inherited t_cat_inherit = 3.
        self.assertEqual(self._run(st="schema_tags", ct=None), 3)

    def test_table_only_matches_the_legacy_behaviour(self):
        # Only directly-tagged certified tables: t_direct_cert, t_two_keys = 2.
        self.assertEqual(self._run(st=None, ct=None), 2)

    def test_both_key_forms_on_one_table_are_not_double_counted(self):
        # t_two_keys carries both cert key forms; pre-aggregation keeps it one table.
        # If it were double-counted the table-only count would be 3, not 2.
        self.assertEqual(self._run(st=None, ct=None), 2)


class NotScoredOutputsTest(unittest.TestCase):
    def _sc(self):
        res, _ = _run_probe({"status": "forbidden"}, [])
        out, pillars = ScoreExclusionTest()._scorecard(res)
        return {**out, "pillars": pillars}

    def test_plan_does_not_present_a_not_scored_pillar_as_zero(self):
        from server.routes import plan
        sc = self._sc()
        digest = plan._scorecard_digest(sc)
        self.assertIn("Domains & Stewardship: NOT SCORED", digest)
        self.assertNotIn("Domains & Stewardship: 0.0", digest)
        md = plan._scorecard_markdown(sc)
        self.assertIn("| Domains & Stewardship | not scored | — |", md)
        self.assertIn("_Not scored: Domains & Stewardship.", md)

    def test_compare_flags_runs_that_scored_different_pillars(self):
        from server.assessment.compare import compare_snapshots
        new = self._sc()
        old = {**new, "overall": {**new["overall"], "excluded_pillars": []}}
        res = compare_snapshots({"id": 1, "scorecard": old}, {"id": 2, "scorecard": new})
        self.assertEqual(res["not_scored_changed"], ["Domains & Stewardship"])
        same = compare_snapshots({"id": 1, "scorecard": new}, {"id": 2, "scorecard": new})
        self.assertEqual(same["not_scored_changed"], [])


class ScoreExclusionTest(unittest.TestCase):
    def _scorecard(self, domains_probe):
        from server.assessment import scoring
        from server.pillars import PILLARS
        probes_out = {p["key"]: {"available": True, "score": 50.0, "signals": [], "gaps": ["g"], "metrics": {}}
                      for p in PILLARS}
        probes_out["domains"] = domains_probe
        pillars = [scoring._assemble_pillar(p, probes_out[p["key"]]) for p in PILLARS]
        return scoring._finalize(pillars), pillars

    def test_excluded_pillar_is_left_out_of_the_overall(self):
        res, _ = _run_probe({"status": "forbidden"}, [])
        out, pillars = self._scorecard(res)
        self.assertEqual(out["overall"]["score"], 50.0)  # not dragged down by a 0
        self.assertEqual([e["name"] for e in out["overall"]["excluded_pillars"]], ["Domains & Stewardship"])
        self.assertIn("MANAGE DISCOVER", out["overall"]["excluded_pillars"][0]["reason"])
        self.assertTrue(next(p for p in pillars if p["key"] == "domains")["score_excluded"])

    def test_other_unavailable_pillars_still_count_as_zero(self):
        out, _ = self._scorecard({"available": False, "score": 0.0, "signals": [], "gaps": [], "metrics": {}})
        self.assertLess(out["overall"]["score"], 50.0)
        self.assertEqual(out["overall"]["excluded_pillars"], [])


if __name__ == "__main__":
    unittest.main()

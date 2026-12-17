"""Metadata pillar: per-table metadata detail (#201).

Beneath the schema-level comment-coverage percentages, the probe exposes a per-table
drill-down naming the specific tables (and how many of their columns) that lack a
description, column comments, or governed tags — so a user can act on individual
tables instead of a bare aggregate. It is a best-effort REPORTING extra derived from
the same information_schema signals that drive the score, so it must never change the
score and must degrade gracefully when a read fails.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from server.assessment import probes


def _classify(sql: str) -> str:
    """Which per-table query a mocked execute_sql was handed."""
    if "table_tags" in sql or "catalog_name AS cat" in sql:
        return "tags"
    if "GROUP BY table_catalog, table_schema, table_name" in sql:
        return "columns"
    return "tables"


# Three tables across two schemas, worst coverage last so sorting is exercised.
_TABLES = [
    {"cat": "sales", "sch": "public", "tbl": "customers", "commented": 1},  # has description
    {"cat": "sales", "sch": "public", "tbl": "orders", "commented": 0},     # no description
    {"cat": "sales", "sch": "ops", "tbl": "events", "commented": 0},        # no description
]
_COLUMNS = [
    {"cat": "sales", "sch": "public", "tbl": "customers", "total": 5, "commented": 5},  # 100%
    {"cat": "sales", "sch": "public", "tbl": "orders", "total": 4, "commented": 1},     # 25%
    {"cat": "sales", "sch": "ops", "tbl": "events", "total": 2, "commented": 0},        # 0%
]
_TAGS = [{"cat": "sales", "sch": "public", "tbl": "customers"}]  # only customers is tagged

_SCHEMA_ROWS = [
    {"catalog": "sales", "schema": "ops", "tables": 1},      # worst first
    {"catalog": "sales", "schema": "public", "tables": 2},
]


def _fake(tables=_TABLES, columns=_COLUMNS, tags=_TAGS, raise_on=()):
    async def fake(sql, *a, **k):
        kind = _classify(sql)
        if kind in raise_on:
            raise RuntimeError("PERMISSION_DENIED on " + kind)
        return {"tables": tables, "columns": columns, "tags": tags}[kind]
    return fake


def _run(sources, schema_rows, **fake_kw):
    with patch.object(probes, "execute_sql", AsyncMock(side_effect=_fake(**fake_kw))):
        return asyncio.run(probes._metadata_table_detail(sources, schema_rows))


SYSTEM = {"system_ok": True, "catalogs": ["sales"], "schemas": None}


class TableDetailShapeTest(unittest.TestCase):
    def test_per_table_rows_with_description_columns_and_tags(self):
        drill = _run(SYSTEM, _SCHEMA_ROWS)
        self.assertIsNotNone(drill)
        self.assertEqual(drill["title"], "Per-table metadata (worst first)")
        keys = [c["key"] for c in drill["columns"]]
        self.assertEqual(keys, ["catalog", "schema", "table", "description",
                                "columns", "column_comment_pct", "tags"])
        by_tbl = {r["table"]: r for r in drill["rows"]}
        self.assertEqual(by_tbl["customers"],
                         {"catalog": "sales", "schema": "public", "table": "customers",
                          "description": "Yes", "columns": 5, "column_comment_pct": 100.0, "tags": "Yes"})
        self.assertEqual(by_tbl["orders"]["description"], "No")
        self.assertEqual(by_tbl["orders"]["column_comment_pct"], 25.0)
        self.assertEqual(by_tbl["orders"]["tags"], "No")
        self.assertEqual(by_tbl["events"]["column_comment_pct"], 0.0)

    def test_catalog_and_schema_are_slice_dimensions_table_is_not(self):
        drill = _run(SYSTEM, _SCHEMA_ROWS)
        self.assertEqual(drill["dimensions"], ["catalog", "schema"])

    def test_uncovered_tables_sort_to_the_top(self):
        # "Which tables are uncovered?" — tables with no description, then the least
        # column coverage, must come first so the uncovered portion is obvious (#201).
        drill = _run(SYSTEM, _SCHEMA_ROWS)
        order = [r["table"] for r in drill["rows"]]
        self.assertEqual(order[:2], ["events", "orders"])   # no description, worst columns first
        self.assertEqual(order[-1], "customers")            # fully covered, last
        # Every "uncovered" row is explicitly flagged as missing a description.
        uncovered = [r["table"] for r in drill["rows"] if r["description"] == "No"]
        self.assertEqual(set(uncovered), {"events", "orders"})


class TableDetailResilienceTest(unittest.TestCase):
    def test_tag_read_failure_leaves_tags_unknown_not_false(self):
        drill = _run(SYSTEM, _SCHEMA_ROWS, raise_on=("tags",))
        self.assertIsNotNone(drill)
        self.assertTrue(all(r["tags"] == "—" for r in drill["rows"]))  # em dash = unknown

    def test_core_scan_failure_returns_none(self):
        self.assertIsNone(_run(SYSTEM, _SCHEMA_ROWS, raise_on=("tables",)))
        self.assertIsNone(_run(SYSTEM, _SCHEMA_ROWS, raise_on=("columns",)))

    def test_no_schema_rows_returns_none(self):
        self.assertIsNone(_run(SYSTEM, []))

    def test_unselected_catalog_schema_rows_are_dropped(self):
        # A metastore-wide read can return (catalog, schema) pairs outside the selected
        # set because the two IN-lists are independent; those rows must be filtered out.
        extra = _TABLES + [{"cat": "sales", "sch": "other", "tbl": "noise", "commented": 0}]
        drill = _run(SYSTEM, _SCHEMA_ROWS, tables=extra)
        self.assertNotIn("noise", {r["table"] for r in drill["rows"]})


class TableDetailBoundingTest(unittest.TestCase):
    def test_schema_selection_is_bounded_by_the_table_budget(self):
        # Many schemas, each far under budget individually: selection stops once the
        # cumulative table count reaches the row budget, so the scan stays small.
        rows = [{"catalog": "c", "schema": f"s{i}", "tables": 100}
                for i in range(probes._METADATA_TABLE_DETAIL_MAX_ROWS)]
        captured = {}

        async def fake(sql, *a, **k):
            captured.setdefault("schemas", sql)
            return []  # no table rows -> helper returns None, we only inspect the SQL

        with patch.object(probes, "execute_sql", AsyncMock(side_effect=fake)):
            asyncio.run(probes._metadata_table_detail({"system_ok": True, "catalogs": ["c"]}, rows))
        # 100 tables/schema reaches the 1000-row budget after ~10 schemas, well under
        # the 100-schema cap, so only a handful of schema names are in the IN-list.
        n_schemas = captured["schemas"].count("'s")
        self.assertLessEqual(n_schemas, 11)

    def test_schema_selection_is_bounded_by_the_schema_cap(self):
        rows = [{"catalog": "c", "schema": f"s{i}", "tables": 1} for i in range(500)]
        captured = {}

        async def fake(sql, *a, **k):
            captured.setdefault("schemas", sql)
            return []

        with patch.object(probes, "execute_sql", AsyncMock(side_effect=fake)):
            asyncio.run(probes._metadata_table_detail({"system_ok": True, "catalogs": ["c"]}, rows))
        self.assertEqual(captured["schemas"].count("'s"), probes._METADATA_TABLE_DETAIL_MAX_SCHEMAS)


class TableDetailSourcesTest(unittest.TestCase):
    def test_system_mode_reads_the_metastore_wide_views(self):
        tbl, col, tag = probes._table_detail_sources({"system_ok": True}, ["a", "b"])
        self.assertEqual(tbl, "system.information_schema.tables")
        self.assertEqual(col, "system.information_schema.columns")
        self.assertEqual(tag, "system.information_schema.table_tags")

    def test_per_catalog_mode_unions_named_columns_only(self):
        tbl, col, tag = probes._table_detail_sources({"system_ok": False}, ["a", "b"])
        self.assertIn("SELECT table_catalog, table_schema, table_name, comment "
                      "FROM `a`.information_schema.tables UNION ALL", tbl)
        self.assertIn("`b`.information_schema.columns", col)
        self.assertIn("SELECT catalog_name, schema_name, table_name FROM `a`.information_schema.table_tags", tag)
        self.assertNotIn("SELECT *", tbl)


if __name__ == "__main__":
    unittest.main()

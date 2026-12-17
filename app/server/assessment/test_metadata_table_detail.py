"""Metadata pillar: per-table metadata detail (#201).

Beneath the schema-level comment-coverage percentages, the probe exposes a per-table
drill-down naming the specific tables, the NAMES of the uncommented columns, and the
tag status — so a user can act on individual tables and columns instead of a bare
aggregate. It is a best-effort REPORTING extra derived from the same information_schema
signals that drive the score, so it must never change the score, must stay bounded on a
wide metastore (ordering + caps pushed into SQL; detail reads scoped to exact table
tuples), and must disclose when schemas/tables are left out.
"""
import asyncio
import unittest
from unittest.mock import patch

from server.assessment import probes


def _classify(sql: str) -> str:
    """Which per-table query a mocked execute_sql was handed."""
    if "has_desc" in sql:
        return "select"
    if "ROW_NUMBER" in sql:
        return "names"
    return "tags"


# Worst-first selection fixture: customers fully covered, orders/events uncovered.
_SELECT = [
    {"cat": "sales", "sch": "ops", "tbl": "events", "col_total": 2, "col_commented": 0, "has_desc": 0},
    {"cat": "sales", "sch": "public", "tbl": "orders", "col_total": 4, "col_commented": 1, "has_desc": 0},
    {"cat": "sales", "sch": "public", "tbl": "customers", "col_total": 5, "col_commented": 5, "has_desc": 1},
]
_NAMES = [
    {"cat": "sales", "sch": "ops", "tbl": "events", "column_name": "event_type"},
    {"cat": "sales", "sch": "ops", "tbl": "events", "column_name": "ts"},
    {"cat": "sales", "sch": "public", "tbl": "orders", "column_name": "total_amount"},
    {"cat": "sales", "sch": "public", "tbl": "orders", "column_name": "ship_date"},
    {"cat": "sales", "sch": "public", "tbl": "orders", "column_name": "status"},
]
_TAGS = [{"cat": "sales", "sch": "public", "tbl": "customers"}]

_SCHEMA_ROWS = [
    {"catalog": "sales", "schema": "ops", "tables": 1},      # worst first
    {"catalog": "sales", "schema": "public", "tables": 2},
]

SYSTEM = {"system_ok": True, "catalogs": ["sales"], "schemas": None}


class _Recorder:
    """Mock execute_sql that records each query by kind and returns a fixture."""

    def __init__(self, select=_SELECT, names=_NAMES, tags=_TAGS, raise_on=()):
        self.by_kind = {"select": select, "names": names, "tags": tags}
        self.sql = {}
        self.raise_on = raise_on

    async def __call__(self, sql, *a, **k):
        kind = _classify(sql)
        self.sql[kind] = sql
        if kind in self.raise_on:
            raise RuntimeError("PERMISSION_DENIED on " + kind)
        return self.by_kind[kind]


def _run(sources, schema_rows, rec=None, total_schemas=None, **rec_kw):
    rec = rec or _Recorder(**rec_kw)
    # Patch with the async callable directly (AsyncMock won't await an instance's
    # __call__), so `await execute_sql(...)` runs the recorder's coroutine.
    with patch.object(probes, "execute_sql", rec):
        out = asyncio.run(probes._metadata_table_detail(sources, schema_rows, total_schemas=total_schemas))
    return out, rec


class TableDetailShapeTest(unittest.TestCase):
    def test_per_table_rows_name_the_uncommented_columns(self):
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS)
        self.assertIsNotNone(drill)
        self.assertEqual(drill["title"], "Per-table metadata (worst first)")
        self.assertEqual([c["key"] for c in drill["columns"]],
                         ["catalog", "schema", "table", "description", "columns",
                          "column_comment_pct", "uncommented_columns", "tags"])
        by_tbl = {r["table"]: r for r in drill["rows"]}
        # Row-specific: each status + the actual missing column NAMES belong to the
        # right table (finding 1 — not just a count or a value "somewhere").
        self.assertEqual(by_tbl["orders"]["description"], "No")
        self.assertEqual(by_tbl["orders"]["column_comment_pct"], 25.0)
        self.assertEqual(by_tbl["orders"]["uncommented_columns"], "total_amount, ship_date, status")
        self.assertEqual(by_tbl["orders"]["tags"], "No")
        self.assertEqual(by_tbl["events"]["uncommented_columns"], "event_type, ts")
        self.assertEqual(by_tbl["events"]["column_comment_pct"], 0.0)
        # A fully-covered table lists no uncommented columns and shows its tag.
        self.assertEqual(by_tbl["customers"]["uncommented_columns"], "—")
        self.assertEqual(by_tbl["customers"]["description"], "Yes")
        self.assertEqual(by_tbl["customers"]["tags"], "Yes")

    def test_catalog_and_schema_are_slice_dimensions_table_is_not(self):
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS)
        self.assertEqual(drill["dimensions"], ["catalog", "schema"])

    def test_uncovered_tables_sort_to_the_top(self):
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS)
        order = [r["table"] for r in drill["rows"]]
        self.assertEqual(order[:2], ["events", "orders"])  # no description, worst columns first
        self.assertEqual(order[-1], "customers")           # fully covered, last


class UncommentedColumnFormattingTest(unittest.TestCase):
    def test_truncation_marker_when_a_wide_table_has_more_uncommented_than_listed(self):
        names = [f"c{i}" for i in range(probes._METADATA_TABLE_DETAIL_MAX_COLS)]
        cell = probes._format_uncommented(names, uncommented_count=len(names) + 5)
        self.assertTrue(cell.endswith("(+5 more)"))
        self.assertIn("c0", cell)

    def test_none_uncommented_is_a_dash(self):
        self.assertEqual(probes._format_uncommented([], 0), "—")

    def test_name_read_failure_falls_back_to_a_count(self):
        self.assertEqual(probes._format_uncommented(None, 3), "3 uncommented")


class TableDetailResilienceTest(unittest.TestCase):
    def test_tag_read_failure_leaves_tags_unknown_not_false(self):
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS, raise_on=("tags",))
        self.assertTrue(all(r["tags"] == "—" for r in drill["rows"]))

    def test_column_name_read_failure_degrades_to_counts(self):
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS, raise_on=("names",))
        by_tbl = {r["table"]: r for r in drill["rows"]}
        self.assertEqual(by_tbl["orders"]["uncommented_columns"], "3 uncommented")
        self.assertIn("Column names could not be read", drill["note"])

    def test_selection_failure_returns_none(self):
        self.assertIsNone(_run(SYSTEM, _SCHEMA_ROWS, raise_on=("select",))[0])

    def test_no_schema_rows_returns_none(self):
        self.assertIsNone(_run(SYSTEM, [])[0])


class TableDetailBoundingTest(unittest.TestCase):
    def test_oversized_first_schema_does_not_pull_in_more_scan_scope(self):
        # A huge worst schema is always included, but its size stops further schemas
        # from being added (budget checked BEFORE adding) — finding 2.
        rows = [
            {"catalog": "c", "schema": "big", "tables": probes._METADATA_TABLE_DETAIL_SCAN_BUDGET + 1},
            {"catalog": "c", "schema": "small", "tables": 1},
        ]
        _, rec = _run(SYSTEM, rows)
        sel_sql = rec.sql["select"]
        self.assertIn("'big'", sel_sql)
        self.assertNotIn("'small'", sel_sql)          # not scanned
        # The row cap + worst-first ordering are pushed into SQL, so a huge schema
        # never ships more than the cap regardless of its table count.
        self.assertIn(f"LIMIT {probes._METADATA_TABLE_DETAIL_MAX_ROWS}", sel_sql)
        self.assertIn("ORDER BY has_desc ASC", sel_sql)

    def test_schema_count_cap_is_respected(self):
        rows = [{"catalog": "c", "schema": f"s{i}", "tables": 1} for i in range(500)]
        _, rec = _run(SYSTEM, rows)
        # One OR-ed pair per scanned schema; capped at the schema ceiling. Count the
        # pair-predicate openings "(c.table_catalog = " (the JOIN ON clause has no "(").
        self.assertEqual(rec.sql["select"].count("(c.table_catalog ="),
                         probes._METADATA_TABLE_DETAIL_MAX_SCHEMAS)

    def test_overlapping_schema_names_across_catalogs_match_exact_pairs(self):
        # Same schema name in two catalogs must match as exact (catalog, schema) pairs,
        # never an independent IN-list that would cross-join them — finding 2.
        rows = [{"catalog": "a", "schema": "shared", "tables": 1},
                {"catalog": "b", "schema": "shared", "tables": 1}]
        _, rec = _run(SYSTEM, rows)
        sel = rec.sql["select"]
        self.assertIn("(c.table_catalog = 'a' AND c.table_schema = 'shared')", sel)
        self.assertIn("(c.table_catalog = 'b' AND c.table_schema = 'shared')", sel)
        self.assertNotIn("table_schema IN (", sel)  # no independent cross-joining IN-list

    def test_detail_reads_target_exact_table_tuples(self):
        # The column-name and tag reads are restricted to the selected tables as whole
        # (catalog, schema, table) tuples, not independent IN-lists — finding 2.
        _, rec = _run(SYSTEM, _SCHEMA_ROWS)
        for kind in ("names", "tags"):
            self.assertIn("concat_ws(", rec.sql[kind])
            self.assertNotIn("table_name IN (", rec.sql[kind])


class TableDetailDisclosureTest(unittest.TestCase):
    def test_omitted_schemas_are_disclosed_with_a_count(self):
        # 2 schemas scanned but 50 uncovered schemas exist -> 48 omitted, disclosed.
        drill, _ = _run(SYSTEM, _SCHEMA_ROWS, total_schemas=50)
        self.assertIn("48 more schema(s) are not shown", drill["note"])
        self.assertIn("narrow the catalog/schema scope", drill["note"])

    def test_truncated_tables_are_disclosed_and_counted(self):
        # The scanned schemas hold 9 tables (1 + 8) but only 3 rows come back -> the
        # remaining tables are disclosed, and total_rows carries the true count.
        rows = [{"catalog": "sales", "schema": "ops", "tables": 1},
                {"catalog": "sales", "schema": "public", "tables": 8}]
        drill, _ = _run(SYSTEM, rows)
        self.assertEqual(drill["total_rows"], 9)
        self.assertIn("6 further table(s) in those schemas are not listed", drill["note"])

    def test_no_note_when_nothing_is_omitted(self):
        # All tables fit and no schemas are left out -> no "results limited" note.
        rows = [{"catalog": "sales", "schema": "ops", "tables": 1},
                {"catalog": "sales", "schema": "public", "tables": 2}]
        drill, _ = _run(SYSTEM, rows, total_schemas=2)
        self.assertNotIn("note", drill)


class TableDetailSourcesTest(unittest.TestCase):
    def test_system_mode_reads_the_metastore_wide_views(self):
        col, tbl, tag = probes._table_detail_sources({"system_ok": True}, ["a", "b"])
        self.assertEqual(col, "system.information_schema.columns")
        self.assertEqual(tbl, "system.information_schema.tables")
        self.assertEqual(tag, "system.information_schema.table_tags")

    def test_per_catalog_mode_unions_named_columns_only(self):
        col, tbl, tag = probes._table_detail_sources({"system_ok": False}, ["a", "b"])
        self.assertIn("SELECT table_catalog, table_schema, table_name, column_name, comment, ordinal_position "
                      "FROM `a`.information_schema.columns UNION ALL", col)
        self.assertIn("`b`.information_schema.tables", tbl)
        self.assertIn("SELECT catalog_name, schema_name, table_name FROM `a`.information_schema.table_tags", tag)
        self.assertNotIn("SELECT *", col)


if __name__ == "__main__":
    unittest.main()

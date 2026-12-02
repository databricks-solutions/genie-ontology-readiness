"""Count-only, read-only diagnostics for serialized Genie SQL snippets (#91)."""
import asyncio
import copy
import json
from unittest.mock import AsyncMock, patch

import pytest

from server.assessment import probes
from server.assessment.test_genie_deferred import FakeResponse
from server.signal_spec import genie_usage_score


KEYS = ("filters_snippets", "expressions_snippets", "measures_snippets")
# Synthetic markers only: no workspace SQL, identifiers, or customer values.
SQL_MARKER = "synthetic_source.synthetic_column = 'synthetic_private_value_91'"


@pytest.fixture
def definition():
    return {"title": "Synthetic agent", "serialized_space": json.dumps({
        "instructions": {"sql_snippets": {
            "filters": [{"id": "a", "sql": [SQL_MARKER]}],
            "expressions": [{"id": "b", "sql": [SQL_MARKER]}, {"id": "c", "sql": ["1", " + 2"]}],
            "measures": [{"id": "d", "sql": [SQL_MARKER]}],
        }},
    })}


def test_counts_categories_and_rejects_malformed_entries(definition):
    payload = json.loads(definition["serialized_space"])
    payload["instructions"]["sql_snippets"]["filters"] += [
        None, 3, {}, {"sql": SQL_MARKER}, {"sql": []}, {"sql": [" "]},
        {"sql": [None]}, {"sql": ["1", 2]}, {"sql": {"text": SQL_MARKER}},
    ]
    for serialized in (payload, json.dumps(payload)):
        status, counts = probes._serialized_counts({"serialized_space": serialized}, "s1", "Agent")
        assert status == "ok"
        assert [counts[k] for k in KEYS] == [1, 2, 1]
        assert SQL_MARKER not in json.dumps(counts)


@pytest.mark.parametrize("payload", [{}, {"instructions": None}, {"instructions": []},
                                     {"instructions": {"sql_snippets": []}},
                                     {"instructions": {"sql_snippets": {"filters": "bad"}}}])
def test_readable_missing_or_malformed_categories_are_empty(payload):
    status, counts = probes._serialized_counts({"serialized_space": payload}, "s1", "Agent")
    assert status == "ok"
    assert [counts[k] for k in KEYS] == [0, 0, 0]


def test_deferred_cache_privacy_partial_permissions_and_score_invariance(definition, caplog):
    asyncio.run(_check_deferred_privacy_and_score(definition, caplog))


async def _check_deferred_privacy_and_score(definition, caplog):
    caplog.set_level("DEBUG", logger=probes.__name__)
    probes._genie_cache.clear()
    rows = [{"space_id": "01f1aaaa", "agent": "Unreadable", "type": "Standalone"},
            {"space_id": "01f1bbbb", "agent": "Readable", "type": "Standalone"}]
    body = copy.deepcopy(definition)
    calls = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            calls.append(url)
            return FakeResponse(403, {}) if url.endswith("aaaa") else FakeResponse(200, body)

    audit = {"total": 2, "active_30d": 1, "distinct_users_30d": 5,
             "questions_30d": 40, "recency_days": 3}
    try:
        with patch.object(probes.aiohttp, "ClientSession", return_value=Session()), \
             patch.object(probes, "get_workspace_host", return_value="https://example.com"), \
             patch.object(probes, "get_auth_headers", return_value={"Authorization": "synthetic"}), \
             patch.object(probes, "_genie_audit_counts", AsyncMock(return_value=audit)), \
             patch.object(probes, "_genie_audit_rows", AsyncMock(return_value=rows)):
            initial = await probes.probe_genie_agents()
            assert calls == []  # Inspection remains deferred until after scoring.
            first = await probes.enrich_genie_probe(initial)
            spaces = first["metrics"]["spaces"]
            assert spaces[0]["readable"] is False
            assert [spaces[0][k] for k in KEYS] == [None, None, None]
            assert spaces[1]["readable"] is True
            assert [spaces[1][k] for k in KEYS] == [1, 2, 1]
            cached = await probes.enrich_genie_probe(initial)
            assert cached == first
            assert len(calls) == 2  # Both count-only success and denial cached.
            retained = repr(probes._genie_cache)
            for marker in (SQL_MARKER, "synthetic_private_value_91", "synthetic_source", "sql_snippets"):
                assert marker not in retained
                assert marker not in json.dumps(first)
                assert marker not in caplog.text
            assert len(probes._genie_cache) == 2
            # Change only diagnostics: score, signals, and gaps must stay identical.
            for serialized in ({}, {"instructions": {"sql_snippets": {"measures": [
                    {"sql": [SQL_MARKER]} for _ in range(20)]}}}):
                probes._genie_cache.clear()
                body["serialized_space"] = serialized
                enriched = await probes.enrich_genie_probe(initial)
                for key in ("score", "signals", "gaps", "gap_ids"):
                    assert enriched[key] == first[key] == initial[key]
                assert enriched["score"] == genie_usage_score(2, 1, 5, 40, 3)
    finally:
        probes._genie_cache.clear()


@pytest.mark.parametrize("serialized", [None, "{malformed", [], 3])
def test_unreadable_definition_is_not_zero(serialized):
    assert probes._serialized_counts({"serialized_space": serialized}, "s1", "Agent") == ("forbidden", None)
    assert all(probes._curation_not_readable("Agent")[key] is None for key in KEYS)

"""Assemble the readiness scorecard from read-only probe results.

Scores are a deterministic function of the technical findings only (no
self-assessment), so repeated runs on the same workspace are directly comparable.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from server.pillars import (
    PILLARS,
    PILLARS_BY_KEY,
    LEVEL_LABELS,
    level_from_score,
    readiness_stage,
    readiness_guidance,
    TOP_GAPS_LIMIT,
)
from server.assessment.probes import (
    PROBES,
    prime_request_sources,
    reset_request_sources,
    _progress_sink,
    enrich_genie_probe,
)
from server.assessment.genie_mcp import GENIE_MCP_BUDGET_SECONDS
from server.behavior_flags import effective, probe_genie_mcp_override, set_behavior_overrides
from server.config import set_user_token
from server.effective_config import probe_genie_mcp as _effective_probe_genie_mcp
from server.sql_client import (
    start_identity_capture,
    resolved_identity,
    start_query_capture,
    captured_queries,
    submit_without_wait,
)
from server.workspace_filter import set_catalog_scope, set_schema_scope, set_workspace_filter
from server.content.library import best_practices_for, capability_summary
from server.impact import OVERALL_FRAMING, gap_impact, pillar_impact
from server.security import safe_error

logger = logging.getLogger(__name__)
# The deferred Genie enrichment (names + curation) base budget. When the opt-in live
# MCP probe (#91) is enabled it runs inside the same deferred phase, so the cap is
# extended by its self-contained wall-clock budget — the default path (flag off) keeps
# the exact 45 s it always had. The flag is read through the EFFECTIVE Genie-MCP value
# — a per-request override (#190) over the admin-persisted override over the deploy-time
# default (effective_config, #192) — so an admin can toggle it without a redeploy. The
# audit-based score is delivered before this runs, so neither value delays the score.
_GENIE_ENRICH_BASE_SECONDS = 45


def _genie_enrich_timeout_seconds() -> float:
    """The deferred-enrichment timeout for the EFFECTIVE Genie-MCP flag: the base budget,
    plus the MCP wall-clock budget when the live probe is on (per-request override →
    admin-persisted override → deployed default)."""
    mcp_on = effective(probe_genie_mcp_override(), _effective_probe_genie_mcp())
    return _GENIE_ENRICH_BASE_SECONDS + (GENIE_MCP_BUDGET_SECONDS if mcp_on else 0)


def _error_probe(detail: str) -> dict:
    return {"available": False, "score": 0.0, "signals": [], "gaps": [], "note": detail, "metrics": {}}


def _gap_impacts(probe: dict) -> list[str | None]:
    """One impact statement per gap, aligned with ``probe["gaps"]``.

    A probe that sends ``gap_ids`` gets a statement per gap. A probe without ids,
    or with ids that do not line up with its gaps, gets None for every gap. The
    pillar-level statement then stands in for those gaps.
    """
    gaps = probe.get("gaps") or []
    gap_ids = probe.get("gap_ids") or []
    if len(gap_ids) != len(gaps):
        return [None] * len(gaps)
    return [gap_impact(gid) for gid in gap_ids]


def _assemble_pillar(pillar_def: dict, probe: dict) -> dict:
    """Turn one probe result into a pillar scorecard entry.

    The pillar score is exactly the probe's technical score when the probe ran,
    otherwise 0. This keeps scoring deterministic and findings-based.
    """
    key = pillar_def["key"]
    tech_available = bool(probe.get("available"))
    tech_score = float(probe.get("score") or 0.0)
    score = tech_score if tech_available else 0.0

    level = level_from_score(score)
    return {
        "key": key,
        "name": pillar_def["name"],
        "short": pillar_def["short"],
        "capability": pillar_def["capability"],
        "weight": pillar_def["weight"],
        "score": score,
        "technical_score": tech_score if tech_available else None,
        "level": level,
        "level_label": LEVEL_LABELS[level],
        "available": tech_available,
        "note": probe.get("note"),
        "signals": probe.get("signals", []),
        "gaps": probe.get("gaps", []),
        # Impact for Genie Ontology (server/impact.py): the fixed pillar statement,
        # shown only under the rule in impact.pillar_impact; and one gap statement
        # per gap (None where the gap has no id).
        "impact": pillar_impact(key, score=score, has_gaps=bool(probe.get("gaps")),
                                available=tech_available),
        "gap_impacts": _gap_impacts(probe),
        "best_practices": best_practices_for(key),
        "summary": capability_summary(pillar_def["capability"]),
        "metrics": probe.get("metrics", {}),
        # Which identity actually served this signal's reads (OBO viewer / SP
        # fallback / SP-forced), so the UI can show whether it reflects the
        # viewer's grants or the app SP's. None when the probe did no instrumented read.
        "identity": probe.get("identity"),
        # Per-catalog/schema/agent/workspace breakdown of where the gap is (#10):
        # {title, columns:[{key,label,unit?}], rows:[{...}]} or None.
        "drill_down": probe.get("drill_down"),
        # Per-table breakdown beneath the schema-level drill-down (#201, Metadata
        # Richness only): which specific tables/columns lack metadata. None otherwise.
        "table_detail": probe.get("table_detail"),
        # The exact SQL this pillar ran, for the "view the query" disclosure (#22).
        "source_queries": probe.get("source_queries", []),
        # When available=False, WHY (insufficient_permission / scan_failed /
        # not_enabled) so the UI can distinguish an access failure from a real 0 (#20).
        "unavailable_reason": probe.get("unavailable_reason"),
        # The probe couldn't measure this pillar for a reason that isn't a readiness gap (e.g.
        # Domains without MANAGE DISCOVER): it is left out of the overall score instead of
        # counting as 0. Only an unavailable pillar can be excluded.
        "score_excluded": bool(probe.get("score_excluded")) and not tech_available,
        "score_excluded_reason": (probe.get("score_excluded_reason")
                                  if probe.get("score_excluded") and not tech_available else None),
    }


def _finalize(pillars_out: list[dict]) -> dict:
    """Compute the overall score + prioritized gaps from all pillar entries."""
    # Pillars marked score_excluded are left out of the weighted average (the weights of the
    # rest are renormalized); every other unavailable pillar still counts as 0.
    scored = [p for p in pillars_out if not p.get("score_excluded")]
    weighted_sum = sum(p["score"] * p["weight"] for p in scored)
    weight_total = sum(p["weight"] for p in scored)
    overall_score = round(weighted_sum / weight_total, 1) if weight_total else 0.0
    overall_level = level_from_score(overall_score)
    stage = readiness_stage(overall_score)

    # Prioritized gaps: lowest-scoring pillars first, weighted by importance.
    ranked = sorted(scored, key=lambda x: (x["score"], -x["weight"]))
    top_gaps = []
    for pil in ranked:
        for i, g in enumerate(pil["gaps"]):
            # The gap's own statement, or the pillar-level statement when it has none.
            impact = pil["gap_impacts"][i] or pil["impact"]
            top_gaps.append({"pillar": pil["name"], "gap": g, "impact": impact})
    top_gaps = top_gaps[:TOP_GAPS_LIMIT]

    return {
        "overall": {
            "score": overall_score,
            "level": overall_level,
            "level_label": LEVEL_LABELS[overall_level],
            "readiness_stage": stage["label"],
            # Gap-driven guidance derived from the customer's actual gaps, not the
            # static per-tier agenda; generic tier detail is the no-gaps fallback.
            "readiness_detail": readiness_guidance(ranked, stage["detail"]),
            "readiness_framing": OVERALL_FRAMING,
            "assessed_at": datetime.now(timezone.utc).isoformat(),
            # Pillars left out of this score (see score_excluded), so a reader knows the
            # average covers fewer pillars.
            "excluded_pillars": [{"key": p["key"], "name": p["name"], "reason": p.get("score_excluded_reason")}
                                 for p in pillars_out if p.get("score_excluded")],
        },
        "top_gaps": top_gaps,
    }


async def _run_probe(key: str) -> tuple[str, dict]:
    """Run a single probe, converting any exception into an unavailable result.

    Each probe runs in its own task (gather/ensure_future copy the context), so
    starting identity capture here scopes the recording to this probe's reads; we
    then attach the resolved identity to the probe result.
    """
    start_identity_capture()
    start_query_capture()
    try:
        probe = await PROBES[key]()
    except Exception as e:
        # This note is returned to the browser and stored in the saved snapshot,
        # so it carries a log reference rather than the exception text (CWE-209).
        reference, _ = safe_error(e, f"probe {key} raised", logger)
        probe = _error_probe(f"This signal could not be assessed. (reference {reference})")
    ident = resolved_identity()
    if ident is not None:
        probe = {**probe, "identity": ident}
    # Attach the SQL this probe ran (explainability), unless the probe already
    # supplied its own curated list (e.g. a REST-only signal with no SQL).
    if "source_queries" not in probe:
        probe = {**probe, "source_queries": captured_queries()}
    return key, probe


async def run_assessment() -> dict:
    """Run every audit probe concurrently; advisory Genie REST is streaming-only."""
    # Resolve data sources once for this assessment; primes a request-scoped cache
    # the probes reuse, so we don't re-resolve per probe (a fan-out under OBO).
    await prime_request_sources()
    results = await asyncio.gather(*(_run_probe(k) for k in PROBES))
    probe_by_key = dict(results)
    pillars_out = [
        _assemble_pillar(p, probe_by_key.get(p["key"], _error_probe("No result")))
        for p in PILLARS
    ]
    return {"pillars": pillars_out, **_finalize(pillars_out)}


async def run_assessment_stream():
    """Async generator: yield each pillar as its probe completes, then a final event.

    Yields {"type":"pillar","pillar":{...}} per pillar (in completion order), then
    {"type":"complete","overall":{...},"top_gaps":[...],"pillars":[...]} with the
    pillars ordered canonically.
    """
    by_key: dict[str, dict] = {}
    # Prime the shared per-request source resolution before dispatching probes.
    await prime_request_sources()

    # A single queue carries both intra-probe progress (pillar_progress) and probe
    # completions. Priming _progress_sink BEFORE creating the probe tasks means each
    # task inherits it (contextvars are copied at task creation), so a probe can emit
    # progress without a changed signature. We drain the queue until every probe has
    # reported completion — interleaving progress events as they arrive.
    q: asyncio.Queue = asyncio.Queue()
    _progress_sink.set(q)

    async def _runner(k: str) -> None:
        key, probe = await _run_probe(k)
        if key == "genie_agents" and probe.get("available"):
            await q.put({"kind": "partial", "key": key, "probe": probe})
            try:
                probe = await asyncio.wait_for(enrich_genie_probe(probe),
                                               timeout=_genie_enrich_timeout_seconds())
            except Exception:
                # Deferred drill-down/REST failures must never replace the audit result.
                probe = {**probe, "metrics": {**probe["metrics"], "enrichment_status": "unavailable"}}
            probe = {**probe, "source_queries": captured_queries()}
        await q.put({"kind": "done", "key": key, "probe": probe})

    tasks = [asyncio.ensure_future(_runner(k)) for k in PROBES]
    remaining = len(tasks)
    try:
        while remaining > 0:
            item = await q.get()
            if item.get("kind") in ("partial", "done"):
                key = item["key"]
                pillar = _assemble_pillar(PILLARS_BY_KEY[key], item["probe"])
                by_key[key] = pillar
                if item["kind"] == "done":
                    remaining -= 1
                yield {"type": "pillar", "pillar": pillar}
            else:
                # Already SSE-shaped progress event ({"type":"pillar_progress",...}).
                yield item
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()

        await asyncio.gather(*tasks, return_exceptions=True)

    ordered = [by_key[p["key"]] for p in PILLARS if p["key"] in by_key]
    yield {"type": "complete", "pillars": ordered, **_finalize(ordered)}


class UnknownPillar(KeyError):
    """The requested pillar key is not one of ``pillars.PILLAR_KEYS``."""


async def run_single_pillar(
    key: str,
    *,
    user_token: Optional[str] = None,
    workspace_filter: Optional[dict] = None,
    catalogs: Optional[list[str]] = None,
    schemas: Optional[list[str]] = None,
    force_sp: Optional[bool] = None,
    assess_uc_pages: Optional[bool] = None,
    probe_genie_mcp: Optional[bool] = None,
) -> dict:
    """Run ONE pillar's probe in isolation and return its assembled scorecard entry.

    The single public composition of the latent per-pillar path, shared by the HTTP
    single-pillar route (#190) and the future MCP tool (#191). It:

    * sets the scope / OBO-token / behavior-flag contextvars (the SAME seams the full
      run uses, so a single pillar scores identically to that pillar inside a full
      assessment for the same scope + identity);
    * primes the shared per-request source resolution;
    * starts identity + query capture (via ``_run_probe``), runs the probe, and runs
      ``enrich_genie_probe`` when ``key == "genie_agents"``;
    * assembles the pillar **without** ``_finalize`` — a one-pillar "overall" would
      renormalize the whole weight onto this pillar and mislead the caller.

    The whole composition runs in its OWN asyncio task. asyncio copies the current
    context into a task at creation and discards the copy when the task ends, so every
    contextvar the composition sets (token, scope, schema/workspace filter, behavior
    flags, SQL submit mode, the primed source cache) stays inside that task and NEVER
    leaks back to the caller — even on probe failure or cancellation. This mirrors how
    ``runs.start_run`` isolates a full background run, and means two sequential calls
    with different scopes/identities can't reuse each other's resolved sources.

    Identity stays strictly under the unchanged OBO-first / SP-fallback policy; a
    ``force_sp`` override only forces SP-only mode for this call (no privilege
    escalation). Raises :class:`UnknownPillar` for a key outside ``PILLAR_KEYS``.
    """
    if key not in PILLARS_BY_KEY:
        raise UnknownPillar(key)

    async def _composition() -> dict:
        set_user_token(user_token)
        set_workspace_filter(workspace_filter)
        set_catalog_scope(catalogs)
        set_schema_scope(schemas)
        set_behavior_overrides(force_sp=force_sp, assess_uc_pages=assess_uc_pages,
                               probe_genie_mcp=probe_genie_mcp)
        # Never inherit a primed resolution copied in from the caller's context.
        reset_request_sources()
        # Mirror the full-run path so any SQL the probe issues is cancellable/consistent.
        submit_without_wait()

        await prime_request_sources()
        _, probe = await _run_probe(key)
        if key == "genie_agents" and probe.get("available"):
            try:
                probe = await asyncio.wait_for(enrich_genie_probe(probe),
                                               timeout=_genie_enrich_timeout_seconds())
            except Exception:
                # Deferred drill-down/REST failures must never replace the audit result.
                probe = {**probe, "metrics": {**probe.get("metrics", {}), "enrichment_status": "unavailable"}}
            probe = {**probe, "source_queries": captured_queries()}
        return _assemble_pillar(PILLARS_BY_KEY[key], probe)

    # Run in a child task so the context copy (and everything primed in it) is thrown
    # away when the task ends; the caller's context is untouched regardless of outcome.
    task = asyncio.ensure_future(_composition())
    try:
        return await task
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                # The task is being torn down (cancellation/outer error); swallow so
                # the original exception from the try is what propagates.
                pass

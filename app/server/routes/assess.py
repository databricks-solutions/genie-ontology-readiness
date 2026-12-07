"""Assessment endpoints — run the readiness scorecard, manage per-user history,
and export a scorecard as a branded PDF."""

import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, Header
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from server.assessment.compare import compare_snapshots
from server.assessment import runs
from server.assessment.scoring import run_assessment, run_single_pillar, UnknownPillar
from server.impact import OVERALL_FRAMING, pillar_impact
from server.pillars import PILLAR_KEYS
from server.routes._shared import _cache_get, _cache_set, current_principal
from server.security import UNATTRIBUTED_PRINCIPAL, safe_error
from server.config import ASSESS_CATALOGS, set_user_token
from server.pdf import (
    build_pdf_document,
    markdown_to_safe_html,
    pdf_export_unavailable_response,
    render_pdf_response,
)
from server.workspace_filter import set_workspace_filter, set_catalog_scope, set_schema_scope, resolve_workspace_filter
from server.scope import normalize_scope
from server import snapshots

logger = logging.getLogger(__name__)
router = APIRouter()

# Header name Databricks Apps uses to forward the end-user's token (on-behalf-of-
# user authorization). When present, assessment metadata reads run as the viewer.
_OBO_HEADER = "x-forwarded-access-token"

# The exported title is length-bounded here; the inline scorecard body is bounded by
# the app-wide 2 MiB BodySizeLimitMiddleware. A scorecard is small structured data, so
# it needs no tighter per-field cap (unlike the plan's free-text Markdown, which adds
# its own _MAX_MARKDOWN on top of the global limit).
_MAX_ASSESS_TITLE = 200


class WorkspaceFilterModel(BaseModel):
    mode: str = "include"  # "include" | "exclude" | "all"
    workspace_ids: list[str] = []


class AssessRequest(BaseModel):
    # Which workspaces the activity-based signals (Genie/Adoption/lineage) should
    # scope to. None / empty ids → the app workspace; mode="all" opts out. Metastore-scoped pillars ignore it.
    workspace_filter: Optional[WorkspaceFilterModel] = None
    # Which catalogs the metadata pillars should assess. Empty → derive from the
    # selected workspaces' bindings (or enumerate all visible catalogs).
    catalogs: list[str] = []
    # Optional schema allowlist. Applied only when ``catalogs`` resolves to a
    # single catalog (the UI only offers this after picking one catalog).
    schemas: list[str] = []
    # Per-request behavior-flag overrides (#190). Each is None by default, meaning
    # "keep the deployed default"; a value overrides it for this run/call only
    # (effective = request -> deployed default; see server.behavior_flags). force_sp
    # stays under the unchanged OBO-first / SP-fallback identity policy.
    force_sp: Optional[bool] = None
    assess_uc_pages: Optional[bool] = None
    probe_genie_mcp: Optional[bool] = None
    genie_space_id: Optional[str] = None


def _behavior_from(req: Optional[AssessRequest]) -> dict:
    """The per-request behavior-flag overrides as a dict for ``runs.start_run`` /
    ``run_single_pillar`` (None entries keep the deployed default)."""
    if req is None:
        return {}
    return {
        "force_sp": req.force_sp,
        "assess_uc_pages": req.assess_uc_pages,
        "probe_genie_mcp": req.probe_genie_mcp,
        "genie_space_id": req.genie_space_id,
    }


@router.get("/assess")
async def assess_get(
    x_forwarded_access_token: Optional[str] = Header(default=None),
    workspace_ids: Optional[str] = None,
    workspace_mode: str = "include",
    catalogs: Optional[str] = None,
    schemas: Optional[str] = None,
):
    """Quick technical-only assessment. Cached briefly. Not persisted.

    Optional ``?workspace_ids=<comma,sep>&workspace_mode=include|exclude`` scopes the
    activity signals (``workspace_mode=all`` explicitly includes all workspaces;
    omitted/empty ids default to the app workspace). ``?catalogs=<comma,sep>`` scopes the metadata pillars (mainly
    for headless/testing; the UI uses the stream body). ``?schemas=<comma,sep>``
    further scopes those pillars when a single catalog is in scope."""
    set_user_token(x_forwarded_access_token)
    ids = [w.strip() for w in (workspace_ids or "").split(",") if w.strip()]
    cat_scope = [c.strip() for c in (catalogs or "").split(",") if c.strip()]
    sch_scope = [s.strip() for s in (schemas or "").split(",") if s.strip()]
    set_workspace_filter({"mode": workspace_mode, "workspace_ids": ids})
    set_catalog_scope(cat_scope or None)
    set_schema_scope(sch_scope or None)
    # Only cache the SP-run result with no filter; a per-user (OBO) or filtered/scoped
    # run is scoped and must not be shared from the cache.
    cacheable = not x_forwarded_access_token and not ids and workspace_mode != "all" and not cat_scope and not sch_scope
    if cacheable:
        cached = _cache_get("assess:technical")
        if cached is not None:
            return cached
    result = await run_assessment()
    if cacheable:
        _cache_set("assess:technical", result)
    return result


def _scope_from(req: Optional[AssessRequest]) -> tuple[Optional[dict], Optional[list[str]], Optional[list[str]]]:
    wsf = req.workspace_filter.model_dump() if req and req.workspace_filter else None
    cat_scope = list(req.catalogs) if req and req.catalogs else None
    sch_scope = list(req.schemas) if req and req.schemas else None
    return wsf, cat_scope, sch_scope


def _run_scope(wsf: Optional[dict], cat_scope: Optional[list[str]], sch_scope: Optional[list[str]]) -> dict:
    """The scope saved with the snapshot, so the trend and Compare line up
    like-for-like runs (#89). The scope as requested and resolved by config (request
    catalogs > workspace bindings, captured by the workspace ids > ASSESS_CATALOGS >
    all), not the final readable-catalog list, which would change whenever a catalog
    is created."""
    resolved = resolve_workspace_filter(wsf)
    return normalize_scope(cat_scope, sch_scope, resolved, env_catalogs=ASSESS_CATALOGS)


# SSE responses must reach the browser as they are written, not buffered.
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@router.post("/assess/runs")
async def assess_run_start(
    req: AssessRequest = Body(default=AssessRequest()),
    wait: float = 0,
    principal: str = Depends(current_principal),
    x_forwarded_access_token: Optional[str] = Header(default=None),
):
    """Start an assessment in the background. Returns ``{"run_id": ...}``.

    Read its events with ``GET /assess/runs/{run_id}/events`` (SSE progress), or poll
    ``GET /assess/runs/{run_id}`` (status) and ``GET /assess/runs/{run_id}/result``
    (the final scorecard) with no SSE. The run is not tied to one request, so it
    survives the Apps proxy's ~300s cut on streamed responses, and it keeps going when
    the browser goes away. Every completed run is auto-saved to the user's history
    (when Lakebase is enabled).

    Optional ``?wait=<seconds>`` blocks (bounded by ``GOR_MAX_RUN_SECONDS``) for the
    run to finish and returns the scorecard inline when it does — a one-call "run +
    wait" for test scripts that don't want to parse SSE. If the wait elapses first,
    the run keeps going and the status JSON is returned (poll ``…/result`` after).

    Per-request behavior-flag overrides (``force_sp``, ``assess_uc_pages``,
    ``probe_genie_mcp``, ``genie_space_id``) on the body apply to this run only.

    One run per user at a time: while one is working this returns 409 with its
    ``run_id``, so the page can open it (``GET /assess/runs/active``) or stop it."""
    wsf, cat_scope, sch_scope = _scope_from(req)
    # Without a forwarded identity every request is the shared bucket: one slot for the
    # whole workspace (the users cannot be told apart, so the slot is shared by all).
    try:
        run = runs.start_run(principal, x_forwarded_access_token, wsf, cat_scope, sch_scope,
                             scope=_run_scope(wsf, cat_scope, sch_scope),
                             keep_going=await snapshots.saves_history(),
                             behavior=_behavior_from(req))
    except runs.ActiveRunExists as e:
        return JSONResponse(
            {"error": "An assessment is already running. Open it, or stop it first.", "run_id": e.run_id},
            status_code=409,
        )
    if wait and wait > 0:
        await runs.wait_for_done(run, wait)
        result = runs.run_result(run)
        if result is not None:
            return result
        return JSONResponse(runs.run_status(run), status_code=202)
    return {"run_id": run.id}


@router.get("/assess/runs/active")
async def assess_run_active(principal: str = Depends(current_principal)):
    """The current user's assessment run that is still working, so the page can
    show its progress again after a reload. ``run_id`` is null when there is none."""
    # ``viewer`` ties a remembered run id to this user; ``shared`` marks the one slot that
    # all users share when no identity is forwarded (the page words its notice for that).
    shared = principal == UNATTRIBUTED_PRINCIPAL
    run = runs.active_run(principal)
    if run is None:
        return {"run_id": None, "viewer": principal, "shared": shared}
    return {"run_id": run.id, "elapsed_s": round(run.elapsed(), 1), "viewer": principal, "shared": shared}


_RUN_GONE = ("This assessment run is no longer available. It expired, or the app restarted. "
             "Start a new assessment.")


@router.get("/assess/runs/{run_id}")
async def assess_run_status(run_id: str, principal: str = Depends(current_principal)):
    """Machine-readable status for a run, with no SSE parsing (#190).

    ``{run_id, state, elapsed_s, error, scope, scope_hash}`` where ``state`` is one of
    ``running`` / ``finished`` / ``cancelled`` / ``error``. 404 when the run is
    unknown, expired, or not this caller's."""
    run = runs.get_run(run_id, principal)
    if run is None:
        return JSONResponse({"error": _RUN_GONE}, status_code=404)
    runs.touch(run)
    return runs.run_status(run)


@router.get("/assess/runs/{run_id}/result")
async def assess_run_result(run_id: str, wait: float = 0, principal: str = Depends(current_principal)):
    """The final scorecard held on the run object, with no SSE and no Lakebase
    dependency (#190): ``{run_id, overall, pillars, top_gaps, scope, scope_hash}``
    (plus ``snapshot_id`` / ``snapshot_saved`` when history is on). Stays readable for
    the run's retained lifetime regardless of history.

    Optional ``?wait=<seconds>`` long-polls (bounded by ``GOR_MAX_RUN_SECONDS``) for a
    still-running assessment to finish. When the run is still running after the wait,
    returns the status JSON with HTTP 202 so the caller can poll again."""
    run = runs.get_run(run_id, principal)
    if run is None:
        return JSONResponse({"error": _RUN_GONE}, status_code=404)
    if wait and wait > 0 and not run.done:
        await runs.wait_for_done(run, wait)
    else:
        runs.touch(run)
    result = runs.run_result(run)
    if result is not None:
        return result
    # No scorecard: either still running (long-poll elapsed) or the run failed/stopped.
    return JSONResponse(runs.run_status(run), status_code=202)


@router.get("/assess/runs/{run_id}/events")
async def assess_run_events(run_id: str, after: int = 0, principal: str = Depends(current_principal)):
    """SSE window of a run's events, from event ``after`` on. Sends a keepalive
    comment every few seconds. Ends with ``{"type":"end"}`` when the run is done,
    or ``{"type":"reconnect","next":n}`` when the client must reconnect with
    ``after=n``."""
    run = runs.get_run(run_id, principal)
    if run is None:
        return JSONResponse(
            {"error": "This assessment run is no longer available. It expired, or the app restarted. "
                      "Start a new assessment."},
            status_code=404,
        )
    return StreamingResponse(runs.stream_events(run, after), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.delete("/assess/runs/{run_id}")
async def assess_run_cancel(run_id: str, principal: str = Depends(current_principal)):
    """Stop a run that is still working. 404 when there is nothing to stop (it
    already finished, is saving its result, or is not this user's)."""
    if not runs.cancel_run(run_id, principal):
        return JSONResponse({"error": "This assessment is no longer running."}, status_code=404)
    return {"cancelled": True}


@router.post("/assess/stream")
async def assess_stream(
    req: AssessRequest = Body(default=AssessRequest()),
    principal: str = Depends(current_principal),
    x_forwarded_access_token: Optional[str] = Header(default=None),
):
    """One-request stream of a whole assessment (kept for headless callers).

    Same events as before, now with keepalives. The run stops when the client
    disconnects. Behind the Apps proxy a long run can still be cut at ~300s; the
    UI uses ``/assess/runs`` instead, which reconnects.

    Body: {"workspace_filter": {"mode": "include"|"exclude", "workspace_ids": [...]}}
    scopes the activity-based signals; omit / empty for all workspaces."""
    wsf, cat_scope, sch_scope = _scope_from(req)
    # Not exclusive: a script must not cancel the same user's run in the browser.
    run = runs.start_run(principal, x_forwarded_access_token, wsf, cat_scope, sch_scope, exclusive=False,
                         scope=_run_scope(wsf, cat_scope, sch_scope), keep_going=False)
    return StreamingResponse(runs.stream_whole_run(run), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/assess/pillars/{pillar_key}")
async def assess_pillar(
    pillar_key: str,
    req: AssessRequest = Body(default=AssessRequest()),
    x_forwarded_access_token: Optional[str] = Header(default=None),
):
    """Run ONE readiness pillar in isolation against a scope, with no full 7-pillar
    run (#190) — the fast programmatic path for iterating on a single probe.

    ``pillar_key`` must be one of the canonical keys (``uc_foundation``, ``metadata``,
    ``relationships``, ``metrics``, ``genie_agents``, ``domains``, ``adoption``); any
    other value → 400. The body carries the same scope (``catalogs`` / ``schemas`` /
    ``workspace_filter``) and per-request behavior-flag overrides as a full run.

    Returns the pillar's scorecard entry — ``{key, score, level, available, signals,
    gaps, metrics, identity, source_queries, ...}``. A pillar whose data the caller
    can't read degrades gracefully to ``available: false`` (never an error). Identity
    runs under the same OBO-first / SP-fallback policy as the full assessment."""
    if pillar_key not in PILLAR_KEYS:
        return JSONResponse(
            status_code=400,
            content={"error": f"Unknown pillar '{pillar_key}'.", "valid_keys": PILLAR_KEYS},
        )
    wsf, cat_scope, sch_scope = _scope_from(req)
    behavior = _behavior_from(req)
    try:
        pillar = await run_single_pillar(
            pillar_key,
            user_token=x_forwarded_access_token,
            workspace_filter=wsf,
            catalogs=cat_scope,
            schemas=sch_scope,
            **behavior,
        )
    except UnknownPillar:
        # Guarded above, but keep the contract explicit if PILLAR_KEYS drifts.
        return JSONResponse(
            status_code=400,
            content={"error": f"Unknown pillar '{pillar_key}'.", "valid_keys": PILLAR_KEYS},
        )
    except Exception as e:
        reference, message = safe_error(e, f"single-pillar assessment {pillar_key}", logger)
        return JSONResponse(status_code=500, content={"error": message, "reference": reference})
    return pillar


@router.get("/assess/history")
async def assess_history(principal: str = Depends(current_principal)):
    """The current user's past assessment runs (requires Lakebase; empty otherwise)."""
    return {"snapshots": await snapshots.list_snapshots(created_by=principal)}


@router.get("/assess/snapshot/{snapshot_id}")
async def assess_snapshot(snapshot_id: int, principal: str = Depends(current_principal)):
    """Load one past assessment's full scorecard (scoped to the current user)."""
    snap = await snapshots.get_snapshot(snapshot_id, created_by=principal)
    if snap is None:
        return JSONResponse(status_code=404, content={"error": "Assessment not found."})
    return snap


# --- PDF export (issue #15) -------------------------------------------------
# Mirror the plan export: build a branded document from a scorecard sourced from
# EITHER a saved snapshot (snapshot_id, scoped to the requester) or an inline
# scorecard (in-session, when Lakebase history isn't attached). The document is
# a deterministic, executive-ready readout — no LLM, no live re-probing.

_ASSESS_TITLE = "Genie Ontology Readiness — Assessment"


class AssessPdfRequest(BaseModel):
    title: str = Field(default=_ASSESS_TITLE, max_length=_MAX_ASSESS_TITLE)
    snapshot_id: Optional[int] = None
    scorecard: Optional[dict] = None


def _cell(text) -> str:
    """Escape a value for a Markdown table cell (a literal ``|`` would split it)."""
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def _fmt_signal(sig: dict) -> str:
    """One signal as ``**Label:** value unit — detail`` (unit/detail optional)."""
    label = sig.get("label") or ""
    value = sig.get("value")
    unit = sig.get("unit") or ""
    detail = sig.get("detail") or ""
    val = "" if value is None else f"{value}{unit}"
    head = f"**{label}:** {val}".rstrip()
    return f"{head} — {detail}" if detail else head


def _impact_label(text: str) -> str:
    """An impact statement with its label, e.g. ``*Impact for Genie Ontology:* ...``."""
    return f"*Impact for Genie Ontology:* {text}"


def _assessment_markdown(sc: dict) -> str:
    """A deterministic Markdown readout of the scorecard: overall + stage, the
    per-pillar table (score / level / weight), top gaps, then per-pillar detail
    (summary, signals, gaps, recommended practices, and identity attribution).

    Unavailable pillars are labeled rather than shown as a blank/0 (issue #15 AC)."""
    overall = sc.get("overall", {}) or {}
    pillars = sc.get("pillars", []) or []
    top_gaps = sc.get("top_gaps", []) or []

    lines: list[str] = []

    # Overall readiness. Rendered defensively: a legacy/degraded snapshot may carry
    # pillars but a missing or partial `overall`, and the readout must never print a
    # literal "None/100 — LNone" header (issue #15: degrade cleanly).
    score = overall.get("score")
    level = overall.get("level")
    level_label = overall.get("level_label") or ""
    stage = overall.get("readiness_stage") or ""
    detail = overall.get("readiness_detail") or ""
    lines.append("## Overall readiness")
    lines.append("")
    if score is not None:
        header = f"**{score}/100"
        if level is not None:
            header += f" — L{level} {level_label}".rstrip()
        header += "**"
        if stage:
            header += f" · {stage}"
        lines.append(header)
        lines.append("")
    elif stage:
        lines.append(f"**{stage}**")
        lines.append("")
    excluded = [e if isinstance(e, dict) else {"name": str(e)} for e in (overall.get("excluded_pillars") or [])]
    if excluded:
        lines.append(f"_Not scored: {', '.join(e.get('name') or '' for e in excluded)}. The app couldn't measure "
                     f"{'these pillars' if len(excluded) > 1 else 'this pillar'}, so "
                     f"{'they are' if len(excluded) > 1 else 'it is'} left out of the overall score instead of "
                     "counting as 0._")
        for e in excluded:
            if e.get("reason"):
                lines.append(f"- {e.get('name')}: {e['reason']}")
        lines.append("")
    if detail:
        lines.append(detail)
        lines.append("")
    # Frames the score as Genie Ontology readiness (Private Preview; fixed text).
    lines.append(overall.get("readiness_framing") or OVERALL_FRAMING)
    lines.append("")

    # Per-pillar scorecard table.
    if pillars:
        lines.append("## Pillar scores")
        lines.append("")
        lines.append("| Pillar | Score | Maturity | Weight |")
        lines.append("| --- | --- | --- | --- |")
        for p in pillars:
            score_cell = (str(p.get("score")) if p.get("available", True)
                      else "not scored" if p.get("score_excluded") else "n/a")
            maturity = ("—" if p.get("score_excluded")
                        else 'L' + str(p.get('level')) + ' ' + (p.get('level_label') or ''))
            lines.append(
                f"| {_cell(p.get('name'))} | {_cell(score_cell)} "
                f"| {_cell(maturity)} "
                f"| {_cell(p.get('weight'))} |"
            )
        lines.append("")

    # Top gaps.
    if top_gaps:
        lines.append("## Top gaps to close")
        lines.append("")
        for g in top_gaps:
            lines.append(f"- **{g.get('pillar')}** — {g.get('gap')}")
            if g.get("impact"):
                lines.append(f"    - {_impact_label(g['impact'])}")
        lines.append("")

    # Per-pillar detail.
    if pillars:
        lines.append("## Pillar detail")
        lines.append("")
        for p in pillars:
            name = p.get("name") or ""
            available = p.get("available", True)
            if available:
                lines.append(f"### {name} — {p.get('score')}/100 (L{p.get('level')} {p.get('level_label') or ''})")
            elif p.get("score_excluded"):
                lines.append(f"### {name} — not scored")
            else:
                lines.append(f"### {name} — not available")
            lines.append("")

            if not available:
                reason = (p.get("note") or "").strip() or "This pillar could not be assessed for this run."
                lines.append(f"*{reason}*")
                lines.append("")
                continue

            summary = (p.get("summary") or p.get("short") or "").strip()
            if summary:
                lines.append(summary)
                lines.append("")

            # Pillar-level impact, under the same rule as scoring. Legacy snapshots have
            # no stored impact, so the rule is applied to the stored scores instead.
            impact = p.get("impact") or pillar_impact(
                p.get("key") or "", score=p.get("score") or 0.0,
                has_gaps=bool(p.get("gaps")), available=p.get("available", True))
            if impact:
                lines.append(_impact_label(impact))
                lines.append("")

            identity = p.get("identity") or {}
            if identity.get("label"):
                lines.append(f"*Assessed as: {identity.get('label')}.*")
                lines.append("")

            signals = p.get("signals") or []
            if signals:
                lines.append("**Signals**")
                lines.append("")
                for sig in signals:
                    lines.append(f"- {_fmt_signal(sig)}")
                lines.append("")

            gaps = p.get("gaps") or []
            if gaps:
                lines.append("**Gaps**")
                lines.append("")
                gap_impacts = p.get("gap_impacts") or []
                for i, g in enumerate(gaps):
                    lines.append(f"- {g}")
                    gi = gap_impacts[i] if i < len(gap_impacts) else None
                    if gi:
                        lines.append(f"    - {_impact_label(gi)}")
                lines.append("")

            practices = p.get("best_practices") or []
            if practices:
                lines.append("**Recommended practices**")
                lines.append("")
                for bp in practices:
                    lines.append(f"- {bp}")
                lines.append("")

    return "\n".join(lines).strip() + "\n"


def _build_assessment_pdf_html(sc: dict, title: str) -> str:
    """Assemble the branded assessment PDF HTML from a scorecard. Deterministic —
    the Markdown carries no H1, so the shared builder's title renders exactly once."""
    subtitle = "Genie Ontology Readiness assessment · Databricks"
    body_html = markdown_to_safe_html(_assessment_markdown(sc or {}))
    return build_pdf_document(title or _ASSESS_TITLE, body_html, subtitle=subtitle)


def _assessment_filename(title: str) -> str:
    """A dated, reasonable filename base, e.g. ``…-assessment-2026-09-15`` (issue #15)."""
    day = f"{datetime.now(timezone.utc):%Y-%m-%d}"
    base = (title or _ASSESS_TITLE).strip() or _ASSESS_TITLE
    return f"{base} {day}"


@router.post("/assess/pdf")
async def assess_pdf(req: AssessPdfRequest, principal: str = Depends(current_principal)):
    """Export a readiness assessment as a branded PDF.

    The scorecard comes from EITHER a saved snapshot (``snapshot_id``, loaded
    server-side and scoped to the requester) or an inline ``scorecard`` (the
    in-session assessment, when history isn't persisted) — mirroring how plan
    generation handles both paths. The PDF reflects the stored/rendered scores;
    it never re-probes the live workspace.
    """
    unavailable = pdf_export_unavailable_response()
    if unavailable is not None:
        return unavailable
    if req.snapshot_id is not None:
        snap = await snapshots.get_snapshot(req.snapshot_id, created_by=principal)
        if snap is None:
            return JSONResponse(status_code=404, content={"error": "Assessment not found."})
        scorecard = snap.get("scorecard") or {}
    elif req.scorecard is not None:
        scorecard = req.scorecard
    else:
        return JSONResponse(
            status_code=400,
            content={"error": "Provide a snapshot_id or an assessment scorecard."},
        )
    if not isinstance(scorecard, dict) or not scorecard.get("pillars"):
        return JSONResponse(
            status_code=400,
            content={"error": "The assessment is empty — run an assessment first."},
        )

    html_doc = _build_assessment_pdf_html(scorecard, req.title)
    return render_pdf_response(html_doc, _assessment_filename(req.title))
@router.get("/assess/compare")
async def assess_compare(
    baseline: int,
    current: int,
    principal: str = Depends(current_principal),
):
    """Compare two of the user's saved assessments → per-pillar + overall deltas (#12).

    Both snapshots are loaded server-side scoped to the requesting identity, so a
    user can only diff their own history. The result is computed from the stored
    pillar scores — the live workspace is never re-probed. ``baseline`` is the
    earlier/reference run and ``current`` the one being measured against it, so a
    positive delta reads as a gain.
    """
    if baseline == current:
        return JSONResponse(
            status_code=400,
            content={"error": "Pick two different assessments to compare."},
        )
    base = await snapshots.get_snapshot(baseline, created_by=principal)
    cur = await snapshots.get_snapshot(current, created_by=principal)
    missing = [sid for sid, snap in ((baseline, base), (current, cur)) if snap is None]
    if missing:
        return JSONResponse(
            status_code=404,
            content={"error": "Assessment not found.", "missing": missing},
        )
    return compare_snapshots(base, cur)

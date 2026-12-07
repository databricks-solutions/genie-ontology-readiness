"""Background assessment runs that outlive a single HTTP request.

The Databricks Apps proxy cuts a streamed response at about 300 seconds and
expects bytes at least every ~10 seconds. A full assessment on a large account
(hundreds of catalogs) can take longer than that. When one request carried the
whole run, the proxy cut the stream, the browser showed "network error", and
the probes were cancelled with the request.

So a run now executes as a background task. The browser reads its events in
short SSE windows (below the proxy cap), with keepalive comments while the
probes work. When a window closes, the browser reconnects with the sequence
number of the next event it needs, and the stream replays from there.

The registry is in process memory. The app runs one uvicorn process, so every
request reaches the same registry. A restart drops in-flight runs; the events
endpoint then returns 404 and the UI says the run was lost. A run keeps going
when the browser goes away: it is saved when it completes, and the browser can
reattach through ``GET /assess/runs/active``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import AsyncIterator, Optional

from server import snapshots
from server.behavior_flags import set_behavior_overrides
from server.scope import scope_hash
from server.assessment.scoring import run_assessment_stream
from server.config import MAX_RUN_SECONDS as CONFIG_MAX_RUN_SECONDS, set_user_token
from server.effective_config import max_run_seconds as _effective_max_run_seconds
from server.sql_client import submit_without_wait
from server.security import safe_error
from server.workspace_filter import set_catalog_scope, set_schema_scope, set_workspace_filter

logger = logging.getLogger(__name__)

# One SSE window. Below the Apps proxy's ~300s cut, with margin.
STREAM_WINDOW_SECONDS = 240.0
# Keepalive interval. The proxy expects bytes at least every ~10s.
HEARTBEAT_SECONDS = 8.0
# How long a finished run stays readable (for a late reconnect).
FINISHED_TTL_SECONDS = 15 * 60
# A run still working after this long is cancelled (GOR_MAX_RUN_SECONDS,
# default 3 h; parsed in server/config.py with the other deploy settings). This is
# the deployed default; the live cap is read via the effective-config seam (#192)
# in the sweep below, so an admin can change it without a redeploy.
MAX_RUN_SECONDS = CONFIG_MAX_RUN_SECONDS
# A run that nothing is reading, and that cannot keep going on its own (history
# off, or a legacy one-request stream), is cancelled after this long.
ABANDON_SECONDS = 90.0
# The snapshot write has this long before the run gives up on saving it (it is then
# reported as not saved, and the run ends).
SAVE_TIMEOUT_SECONDS = 60.0
# How often the sweeper enforces the limits above.
SWEEP_INTERVAL_SECONDS = 15.0


@dataclass
class AssessmentRun:
    id: str
    principal: str
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    events: list[dict] = field(default_factory=list)
    task: Optional[asyncio.Task] = None
    # Normalized request scope (server.scope), saved with the snapshot (#89).
    scope: Optional[dict] = None
    # A user has one UI run at a time: a second one is refused until this one
    # ends. Legacy one-request streams are not exclusive.
    exclusive: bool = True
    # Why the run was cancelled (None if it was not): USER_STOP, CLIENT_GONE, or a limit.
    cancel_why: Optional[str] = None
    # A run may continue with no browser attached only when its result is saved
    # (history on) and it is a UI run. Otherwise nobody can get the result back,
    # so it is cancelled once nothing has read it for ABANDON_SECONDS.
    keep_going: bool = True
    # Browsers reading the events now, and when one last read them.
    readers: int = 0
    last_read: float = field(default_factory=time.monotonic)
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def done(self) -> bool:
        return self.finished_at is not None

    def elapsed(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started_at

    def append(self, event: dict) -> None:
        self.events.append(event)
        self._notify()

    def finish(self) -> None:
        if self.finished_at is None:
            self.finished_at = time.monotonic()
        self._notify()

    def has_error(self) -> bool:
        return any(e.get("type") == "error" for e in self.events)

    def _notify(self) -> None:
        # Wake every reader waiting on the current event, then arm a fresh one.
        # asyncio is single-threaded and readers take the event with no await
        # between their check and the wait, so no update is missed.
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_for_change(self, timeout: float) -> bool:
        changed = self._changed
        try:
            await asyncio.wait_for(changed.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


_runs: dict[str, AssessmentRun] = {}
_sweeper: Optional[asyncio.Task] = None

# Cancel reason for a run the user (or a script, for the legacy stream) stopped.
USER_STOP = "stopped by the user"
# The legacy stream's client went away (closed, or cut by a proxy): not a user's Stop.
CLIENT_GONE = "the client disconnected"


class ActiveRunExists(Exception):
    """The user already has an exclusive run working; ``run_id`` is that run."""

    def __init__(self, run_id: str):
        super().__init__(run_id)
        self.run_id = run_id


def _cancel(run: AssessmentRun, why: str) -> None:
    if run.task and not run.task.done():
        logger.info("cancelling assessment run %s: %s", run.id, why)
        run.cancel_why = why
        run.task.cancel()


def _cancelled_event(run: AssessmentRun) -> dict:
    """The end of a cancelled run. A user stop (or a legacy client going away) is a
    plain "stopped" (the UI shows no error); a stop by a limit is a failure that says
    which limit."""
    if run.cancel_why in (None, USER_STOP, CLIENT_GONE):
        return _error_event(run, "The assessment was stopped.", reason="cancelled")
    return _error_event(run, f"The assessment was stopped: {run.cancel_why}.", reason="failed")


def _sweep(now: Optional[float] = None) -> None:
    """Forget finished runs past their TTL, cancel runs past the hard cap, and
    cancel a run that cannot keep going (see ``keep_going``) once nothing has
    read it for ABANDON_SECONDS."""
    now = time.monotonic() if now is None else now
    for run_id, run in list(_runs.items()):
        if run.done:
            if now - (run.finished_at or now) > FINISHED_TTL_SECONDS:
                _runs.pop(run_id, None)
        elif now - run.started_at > _effective_max_run_seconds():
            _cancel(run, "it ran past the run time limit")
        elif (not run.keep_going and run.readers == 0
              and now - run.last_read > ABANDON_SECONDS):
            _cancel(run, "nothing was following it, and its result cannot be saved")


async def _sweep_forever() -> None:
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
        try:
            _sweep()
        except Exception:  # never let the sweeper die
            logger.exception("assessment run sweep failed")


def _ensure_sweeper() -> None:
    global _sweeper
    if _sweeper is None or _sweeper.done():
        _sweeper = asyncio.create_task(_sweep_forever(), name="assessment-run-sweeper")


def get_run(run_id: str, principal: str) -> Optional[AssessmentRun]:
    """The run, if it exists and belongs to ``principal`` (else None, so one
    user can't read another user's run by guessing an id)."""
    run = _runs.get(run_id)
    if run is None or run.principal != principal:
        return None
    return run


def active_run(principal: str) -> Optional[AssessmentRun]:
    """The principal's exclusive run that is still working, if any. A run that
    has been stopped no longer counts, at once: its task may take a moment to
    wind down, but a new run must not be refused because of it."""
    for run in _runs.values():
        if (run.principal == principal and run.exclusive and not run.done
                and run.cancel_why is None):
            return run
    return None


def cancel_run(run_id: str, principal: str) -> bool:
    """Stop a run that is still working, at once (also while its result is being
    saved). False when there is nothing to stop: unknown, or already finished."""
    run = get_run(run_id, principal)
    if run is None or run.done:
        return False
    _cancel(run, USER_STOP)
    return True


def _complete_event(run: AssessmentRun) -> Optional[dict]:
    """The run's terminal ``complete`` event (the scorecard), if it produced one."""
    for event in run.events:
        if event.get("type") == "complete":
            return event
    return None


def _error_event_of(run: AssessmentRun) -> Optional[dict]:
    for event in run.events:
        if event.get("type") == "error":
            return event
    return None


def run_state(run: AssessmentRun) -> str:
    """One of ``running`` / ``finished`` / ``cancelled`` / ``error``.

    ``cancelled`` is a user Stop (or a legacy client disconnect); ``error`` is a
    genuine failure (a probe/limit error, or a run that ended with no scorecard)."""
    if not run.done:
        return "running"
    if run.cancel_why in (USER_STOP, CLIENT_GONE):
        return "cancelled"
    if run.has_error():
        return "error"
    return "finished" if _complete_event(run) is not None else "error"


def run_status(run: AssessmentRun) -> dict:
    """Machine-readable status with NO SSE and NO Lakebase dependency (#190).

    ``{run_id, state, elapsed_s, error, scope, scope_hash}`` — ``error`` is the
    failure message when the run failed/was stopped, else ``None``."""
    err = _error_event_of(run)
    return {
        "run_id": run.id,
        "state": run_state(run),
        "elapsed_s": round(run.elapsed(), 1),
        "error": (err.get("error") if err else None),
        "scope": run.scope,
        "scope_hash": scope_hash(run.scope),
    }


def run_result(run: AssessmentRun) -> Optional[dict]:
    """The final scorecard held on the run object, or ``None`` until it completes.

    Read straight from the in-memory ``complete`` event, so it stays retrievable for
    the run's retained lifetime (``FINISHED_TTL_SECONDS``) even when Lakebase history
    is off (#190, gap 1). ``{run_id, overall, pillars, top_gaps, scope, scope_hash,
    snapshot_id?, snapshot_saved?}``."""
    event = _complete_event(run)
    if event is None:
        return None
    result = {
        "run_id": run.id,
        "overall": event.get("overall"),
        "pillars": event.get("pillars"),
        "top_gaps": event.get("top_gaps"),
        "scope": event.get("scope", run.scope),
        "scope_hash": event.get("scope_hash", scope_hash(run.scope)),
    }
    if "snapshot_id" in event:
        result["snapshot_id"] = event.get("snapshot_id")
    if "snapshot_saved" in event:
        result["snapshot_saved"] = event.get("snapshot_saved")
    return result


async def wait_for_done(run: AssessmentRun, timeout: float) -> bool:
    """Block up to ``timeout`` seconds for ``run`` to finish; return whether it did.

    Counts as a reader for the duration (``readers`` / ``last_read``), so a blocking
    long-poll keeps a result-only run alive under the no-reader abandon rule exactly
    as an attached SSE stream does. ``timeout`` is clamped to ``[0, MAX_RUN_SECONDS]``
    so a client can never ask the server to wait past the hard run cap."""
    timeout = max(0.0, min(float(timeout), MAX_RUN_SECONDS))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    run.readers += 1
    run.last_read = time.monotonic()
    try:
        while not run.done:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await run.wait_for_change(min(remaining, HEARTBEAT_SECONDS))
        return run.done
    finally:
        run.readers -= 1
        run.last_read = time.monotonic()


def touch(run: AssessmentRun) -> None:
    """Mark the run as just read, so a bare status/result poll (no long-poll) still
    counts against the no-reader abandon rule."""
    run.last_read = time.monotonic()


def _on_task_done(run: AssessmentRun, task: asyncio.Task) -> None:
    # Runs even when the task was cancelled before _drive's first step (then its
    # try/finally never ran), so a run can never stay "working" forever.
    if not run.done:
        if not run.has_error():
            if task.cancelled():
                run.append(_cancelled_event(run))
            else:
                run.append(_error_event(run, "The assessment stopped unexpectedly.", reason="failed"))
        run.finish()
    # Drop the task (and the context that holds the user's token).
    run.task = None


def start_run(
    principal: str,
    user_token: Optional[str],
    workspace_filter: Optional[dict],
    catalogs: Optional[list[str]],
    schemas: Optional[list[str]],
    exclusive: bool = True,
    scope: Optional[dict] = None,
    keep_going: bool = True,
    behavior: Optional[dict] = None,
) -> AssessmentRun:
    """Start an assessment in the background and return its handle.

    With ``exclusive`` (the UI), the user may have one such run at a time: if one
    is still working, ``ActiveRunExists`` is raised and the caller offers to open
    or stop it. A legacy stream run is not exclusive and never blocks or is
    blocked by one.

    ``behavior`` carries the per-request behavior-flag overrides (#190) — a dict of
    ``force_sp`` / ``assess_uc_pages`` / ``probe_genie_mcp`` with ``None`` entries
    meaning "keep the deployed default". It is applied inside the run task's context so
    it reaches the probe tasks exactly like the scope/token do."""
    _ensure_sweeper()
    _sweep()
    if exclusive:
        active = active_run(principal)
        if active is not None:
            raise ActiveRunExists(active.id)

    run = AssessmentRun(id=uuid.uuid4().hex, principal=principal, exclusive=exclusive, scope=scope,
                        keep_going=keep_going)
    _runs[run.id] = run
    run.task = asyncio.create_task(
        _drive(run, user_token, workspace_filter, catalogs, schemas, behavior or {}),
        name=f"assessment-{run.id[:8]}",
    )
    run.task.add_done_callback(lambda t: _on_task_done(run, t))
    return run


async def _drive(
    run: AssessmentRun,
    user_token: Optional[str],
    workspace_filter: Optional[dict],
    catalogs: Optional[list[str]],
    schemas: Optional[list[str]],
    behavior: Optional[dict] = None,
) -> None:
    # Statements of this run are submitted without a server-side wait, so each one's id
    # is known at once and a Stop can cancel it (see sql_client.execute_sql).
    submit_without_wait()
    # create_task copied the caller's context, so these settings stay local to
    # this run and reach the probe tasks it creates.
    set_user_token(user_token)
    set_workspace_filter(workspace_filter)
    set_catalog_scope(catalogs)
    set_schema_scope(schemas)
    # Per-request behavior-flag overrides (effective = request -> deployed default).
    set_behavior_overrides(**(behavior or {}))
    try:
        async for event in run_assessment_stream():
            if event.get("type") == "complete":
                await _save_snapshot_to_end(event, run)
            run.append(event)
    except asyncio.CancelledError:
        run.append(_cancelled_event(run))
        raise
    except Exception as e:
        # The message is generic on purpose: warehouse errors quote statements
        # and object names. The reference ties it to the full log entry.
        reference, message = safe_error(e, f"assessment run {run.id}", logger)
        run.append(_error_event(run, message, reason="failed", reference=reference, error_type=type(e).__name__))
    finally:
        set_user_token(None)
        run.finish()


async def _save_bounded(event: dict, run: AssessmentRun) -> None:
    """The snapshot write, for at most SAVE_TIMEOUT_SECONDS."""
    try:
        await asyncio.wait_for(_save_snapshot(event, run.principal, run.scope, run.id), SAVE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("snapshot save for run %s took longer than %ss; giving up on it", run.id, SAVE_TIMEOUT_SECONDS)
        event.setdefault("scope", run.scope)
        event.setdefault("scope_hash", scope_hash(run.scope))
        event["snapshot_saved"] = False


async def _save_snapshot_to_end(event: dict, run: AssessmentRun) -> None:
    """Save a completed run. A stop (or a limit) ends the run at once. If the write
    is still in flight then, it finishes in the background and its row is removed
    (see _remove_if_stopped): a stopped run is never in history."""
    save = asyncio.ensure_future(_save_bounded(event, run))
    try:
        await asyncio.shield(save)
    except asyncio.CancelledError:
        save.add_done_callback(lambda _t: _remove_if_stopped(event, run))
        raise


# A stopped run's row is removed. A failed removal is retried, then logged as an error.
REMOVE_ATTEMPTS = 3
REMOVE_RETRY_SECONDS = 2.0
REMOVE_TIMEOUT_SECONDS = 30.0
# Strong references to the removals in flight (a task nobody holds can be dropped).
_removals: set[asyncio.Task] = set()


async def _remove_snapshot(snapshot_id: int, principal: str) -> None:
    """Remove a stopped run's row. delete_snapshot raises whenever the removal is not
    confirmed (database unavailable or failing), so every exception is retried; a
    return, True or False, means the row is removed or was already gone."""
    delay = REMOVE_RETRY_SECONDS
    for attempt in range(1, REMOVE_ATTEMPTS + 1):
        try:
            await asyncio.wait_for(snapshots.delete_snapshot(snapshot_id, principal), REMOVE_TIMEOUT_SECONDS)
            return
        except Exception as e:
            if attempt == REMOVE_ATTEMPTS:
                logger.error(
                    "could not remove snapshot %s of a stopped run after %d attempts (%s): it is still in history",
                    snapshot_id, attempt, e,
                )
                return
            logger.warning("removing snapshot %s failed (attempt %d): %s; retrying", snapshot_id, attempt, e)
            await asyncio.sleep(delay)
            delay *= 2


def _remove_if_stopped(event: dict, run: AssessmentRun) -> None:
    sid = event.get("snapshot_id")
    if sid is not None and run.cancel_why is not None:
        logger.info("run %s was stopped while saving; removing snapshot %s", run.id, sid)
        task = asyncio.ensure_future(_remove_snapshot(sid, run.principal))
        _removals.add(task)
        task.add_done_callback(_removals.discard)


async def _save_snapshot(event: dict, principal: str, scope: Optional[dict] = None,
                         run_id: Optional[str] = None) -> None:
    # run_id names the run in its saved result, so a page can find its own result exactly.
    scorecard = {"overall": event["overall"], "pillars": event["pillars"], "top_gaps": event["top_gaps"],
                 "run_id": run_id}
    event["scope"] = scope
    event["scope_hash"] = scope_hash(scope)
    try:
        sid = await snapshots.save_snapshot(scorecard, created_by=principal, scope=scope)
        event["snapshot_id"] = sid
        event["snapshot_saved"] = sid is not None
    except Exception as e:
        logger.warning(f"snapshot save failed: {e}")
        event["snapshot_saved"] = False


def _error_event(run: AssessmentRun, message: str, *, reason: str, reference: str | None = None,
                 error_type: str | None = None) -> dict:
    done_keys = list(dict.fromkeys(e["pillar"]["key"] for e in run.events if e.get("type") == "pillar"))
    event = {
        "type": "error",
        "error": message,
        "reason": reason,
        "run_id": run.id,
        "elapsed_s": round(run.elapsed(), 1),
        "completed_pillars": done_keys,
    }
    if reference:
        event["reference"] = reference
    if error_type:
        event["error_type"] = error_type
    return event


def sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def stream_events(
    run: AssessmentRun,
    after: int = 0,
    window: Optional[float] = None,
    heartbeat: Optional[float] = None,
    legacy: bool = False,
) -> AsyncIterator[str]:
    """SSE for one window of ``run``, starting at event ``after``.

    Each event carries ``seq`` (its index). The window ends with
    ``{"type": "end"}`` + ``[DONE]`` when the run is finished, or with
    ``{"type": "reconnect", "next": n}`` when the window time is up and the
    client must reconnect with ``after=n``.

    ``legacy`` keeps the old ``/assess/stream`` shape: no ``seq``, no ``end``
    event, just ``[DONE]`` at the end."""
    window = STREAM_WINDOW_SECONDS if window is None else window
    heartbeat = HEARTBEAT_SECONDS if heartbeat is None else heartbeat
    loop = asyncio.get_running_loop()
    deadline = loop.time() + window
    nxt = max(0, after)
    run.readers += 1
    run.last_read = time.monotonic()
    try:
        # Send bytes at once so the proxy sees the response start.
        yield ": connected\n\n"
        while True:
            while nxt < len(run.events):
                yield sse(run.events[nxt] if legacy else {**run.events[nxt], "seq": nxt})
                nxt += 1
            if run.done:
                if not legacy:
                    yield sse({"type": "end", "next": nxt, "elapsed_s": round(run.elapsed(), 1)})
                yield "data: [DONE]\n\n"
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                yield sse({"type": "reconnect", "next": nxt, "elapsed_s": round(run.elapsed(), 1)})
                return
            if not await run.wait_for_change(min(heartbeat, remaining)):
                yield ": keepalive\n\n"
    finally:
        run.readers -= 1
        run.last_read = time.monotonic()


async def stream_whole_run(run: AssessmentRun) -> AsyncIterator[str]:
    """The legacy one-request stream: the whole run in one response, and the run
    is cancelled as soon as the client disconnects (as before)."""
    try:
        async for chunk in stream_events(run, 0, window=math.inf, legacy=True):
            yield chunk
    finally:
        if not run.done:
            _cancel(run, CLIENT_GONE)

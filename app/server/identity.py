"""Shared on-behalf-of-user (OBO) / service-principal (SP) fallback orchestration.

Issue #60, phase 5. The app's read-identity policy — run on-behalf-of the viewer
by default and fall back to the app service principal (SP) on an *authorization*
failure — used to live inline inside ``sql_client.execute_sql``. The Genie
Conversation reads hand-rolled their own, structurally similar, OBO-first /
SP-fallback walk. Phase 5 lifts that decision into ONE well-tested helper here so
both the SQL execution path and the Genie reads share a single code path instead
of each duplicating the retry logic.

``run_obo_with_sp_fallback`` reproduces ``execute_sql``'s exact decision tree and
identity-label *timing*:

* ``force_sp`` (per call) or the deploy-wide ``FORCE_SP`` knob → SP only, no OBO
  attempt; the identity is recorded **before** the attempt (so a failed forced
  read is still attributed), exactly as before.
* no forwarded viewer token → the SP directly (recorded before the attempt).
* otherwise OBO; on an *authorization* error, fall back to the SP, and the
  resolved identity (``obo`` / ``sp_fallback``) is recorded only **after** the
  serving attempt actually succeeds.

The two knobs the Genie path needs are parameters, so neither caller's observable
behavior changes:

* ``allow_sp_fallback`` — whether the SP is a usable identity at all. SQL always
  allows it (``True``); the Genie path passes ``GENIE_ALLOW_SP_FALLBACK``.
* ``sp_unavailable`` — a factory for the exception to raise when the SP is needed
  but not allowed / also fails. SQL leaves it ``None`` (so it re-raises the SP
  error chained from the OBO error, as before); the Genie path raises its
  ``GenieIdentityUnavailable`` instead.
"""

import logging
from typing import Awaitable, Callable, Optional, TypeVar

from server.behavior_flags import effective, force_sp_override
from server.config import get_user_token
from server.effective_config import force_sp as _effective_force_sp

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Substrings that mark a failure as an authorization/permission problem — the only
# case where retrying as the app SP can succeed. Matched case-insensitively against
# the SQL Warehouse / Statement Execution error text. (Moved verbatim from
# sql_client so the shared helper and the SQL path share one definition.)
_AUTHZ_MARKERS = (
    # Explicit permission / authorization denials.
    "permission_denied", "does not have", "not authorized", "access denied",
    "forbidden", "insufficient priv", "unauthorized", "no permission",
    "privilege",            # "requires ... privilege", "insufficient privileges" (narrower than bare "requires")
    "(401)", "(403)",       # HTTP status is wrapped as "SQL Warehouse error (403): ..." — no leading space
    # UC often surfaces a missing catalog/schema grant as the object simply not
    # existing (e.g. [TABLE_OR_VIEW_NOT_FOUND] "... cannot be found", "Catalog system
    # not found"). For the fixed system / information_schema probes here, not-found
    # almost always means a grant the app SP holds is missing for the viewer — so
    # treat it as an authz gap worth the SP fallback rather than dropping the signal.
    # Cover both the error-class tokens ("not_found", "does_not_exist") and the prose forms.
    "not found", "not_found", "cannot be found", "does not exist", "does_not_exist",
)


def is_authz_error(exc: BaseException) -> bool:
    """True when ``exc`` looks like an authorization/permission failure the app SP
    could cover. Recognizes the Databricks SDK's typed transport errors
    (``PermissionDenied`` = 403, ``Unauthenticated`` = 401) directly, and still
    matches the statement-level error *text* markers (a UC ``TABLE_OR_VIEW_NOT_FOUND``
    surfaced as a plain ``Exception``) so SDK-transport and statement-level denials
    both trigger the SP fallback exactly as the pre-migration ``aiohttp`` text match did."""
    try:
        from databricks.sdk.errors import PermissionDenied, Unauthenticated
        if isinstance(exc, (PermissionDenied, Unauthenticated)):
            return True
    except Exception:
        pass
    msg = str(exc).lower()
    return any(m in msg for m in _AUTHZ_MARKERS)


async def run_obo_with_sp_fallback(
    attempt: Callable[[bool], Awaitable[T]],
    *,
    force_sp: bool = False,
    authz_error: Callable[[BaseException], bool] = is_authz_error,
    allow_sp_fallback: bool = True,
    record: Optional[Callable[[str], None]] = None,
    sp_unavailable: Optional[Callable[[], BaseException]] = None,
) -> T:
    """Run ``attempt(force_sp)`` under the app's OBO-first / SP-fallback policy.

    ``attempt`` is awaited with the *effective* ``force_sp`` (``True`` = run as the
    SP, ``False`` = run OBO as the viewer) and returns the read's result. The
    helper owns the identity decision and records it via ``record`` using the SQL
    identity vocabulary (``sp_forced_env`` / ``sp_forced_call`` / ``sp_no_token`` /
    ``obo`` / ``sp_fallback``); callers that don't use that recorder pass
    ``record=None`` and read the resolved identity another way (e.g. the Genie
    reads capture it through the ``attempt`` closure).

    Behavior is byte-for-byte identical to the old inline ``execute_sql`` policy
    when called with the defaults (``allow_sp_fallback=True``,
    ``sp_unavailable=None``).
    """
    def _record(label: str) -> None:
        if record is not None:
            record(label)

    async def _attempt_sp(obo_err: Optional[BaseException] = None) -> T:
        """Run the SP attempt and translate its failure consistently.

        With ``sp_unavailable`` set (the Genie path), ONLY an authorization failure
        (401/403 under Genie's predicate) maps to that error — matching the old
        ``_post_with_identity``, which raised ``GenieIdentityUnavailable`` only when
        the LAST identity was rejected 401/403 and let every other error (500,
        timeout, …) propagate as its own exception. Without ``sp_unavailable`` (the
        SQL path) the SP error propagates unchanged, chained from the OBO error when
        the SP was a fallback. ``obo_err`` is the preceding OBO denial, if any — used
        as the exception ``__cause__`` so it stays visible in the traceback."""
        try:
            return await attempt(True)
        except Exception as sp_err:
            if sp_unavailable is not None and authz_error(sp_err):
                raise sp_unavailable() from (obo_err or sp_err)
            if obo_err is not None:
                raise sp_err from obo_err
            raise

    # Override: SP only, no OBO attempt. Either the per-call override (force_sp), a
    # per-request override (behavior_flags, #190), or the deployment-global SP-only
    # mode (admin-persisted override → deploy-time FORCE_SP default, via effective_config,
    # #192). Recorded before the attempt, so even a failed forced read keeps its
    # attribution. When the SP isn't an allowed identity here (Genie with its SP fallback
    # switched off, even under FORCE_SP), there is no identity to serve the read.
    force_sp_deploy = _effective_force_sp()
    force_sp_effective = effective(force_sp_override(), force_sp_deploy)
    if force_sp or force_sp_effective:
        if not allow_sp_fallback:
            raise sp_unavailable() if sp_unavailable else RuntimeError("no identity available")
        # "env" only when the deployment-global value (admin override → env default)
        # drives it; the per-call arg and the per-request override both read as "call"
        # (they forced this read, not the deployment).
        _record("sp_forced_env" if force_sp_deploy else "sp_forced_call")

        return await _attempt_sp()

    # No forwarded viewer token → nothing to run OBO as; go straight to the SP.
    if not get_user_token():
        if not allow_sp_fallback:
            raise sp_unavailable() if sp_unavailable else RuntimeError("no identity available")
        _record("sp_no_token")
        return await _attempt_sp()

    # Default: try OBO (as the viewer). Fall back to the SP only when the failure
    # looks like an AUTHORIZATION gap (the case the SP can actually cover). Other
    # failures (timeout, bad SQL, warehouse down) would fail identically as the SP,
    # so re-raise them instead of doubling latency with a pointless retry.
    try:
        result = await attempt(False)
    except Exception as obo_err:
        if not authz_error(obo_err):
            raise
        if not allow_sp_fallback:
            # OBO denied and the SP isn't an allowed identity here (e.g. Genie with
            # the SP fallback switched off): surface the caller's dedicated error.
            if sp_unavailable:
                raise sp_unavailable() from obo_err
            raise
        logger.warning(f"OBO read denied ({str(obo_err)[:160]}); falling back to app SP")
        sp_result = await _attempt_sp(obo_err)
        # Record the fallback only once the SP has actually served the read.
        _record("sp_fallback")
        return sp_result
    else:
        _record("obo")
        return result

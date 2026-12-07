"""Per-request overrides for the assessment behavior flags (#190; shared with #192).

``force_sp``, ``assess_uc_pages``, ``probe_genie_mcp`` and ``genie_space_id`` are
deploy-time defaults in :mod:`server.config`, read as module constants at import. A
programmatic request (the assessment API, #190) — and the admin panel (#192) — may
override any of them for the duration of ONE run or call. Each override lives in a
contextvar layered over the deployed default: the *effective* value is the request
override when set, else the deployed default (``effective = request -> deployed
default``).

Scoped exactly like the OBO token (:data:`server.config._user_token`) and the
workspace filter (:mod:`server.workspace_filter`): the handler sets the overrides
before dispatching probes, and contextvars are copied into each probe task, so the
probes and the identity policy read the effective value with no change to their call
signatures.

Each consumer combines these overrides with ITS OWN module default via
:func:`effective`, rather than this module reaching into :mod:`server.config`. That
keeps the deployed defaults patchable in place (``patch.object(config, "FORCE_SP",
...)`` / ``patch.object(probes, "ASSESS_UC_PAGES", ...)``) and avoids an import cycle
with :mod:`server.config`.

``force_sp`` stays strictly under the existing identity policy: a request override of
``True`` only forces SP-only mode for that call (the same effect the deploy-time
``FORCE_SP`` knob already has), routed through ``identity.run_obo_with_sp_fallback``.
It is NOT a side channel that bypasses the OBO-first / SP-fallback walk, and it grants
no privilege the SP fallback could not already reach.
"""

import contextvars
from typing import Optional

# None on every var means "no override" — the consumer keeps its deployed default.
_force_sp: contextvars.ContextVar = contextvars.ContextVar("force_sp_override", default=None)
_assess_uc_pages: contextvars.ContextVar = contextvars.ContextVar("assess_uc_pages_override", default=None)
_probe_genie_mcp: contextvars.ContextVar = contextvars.ContextVar("probe_genie_mcp_override", default=None)
_genie_space_id: contextvars.ContextVar = contextvars.ContextVar("genie_space_id_override", default=None)


def set_behavior_overrides(
    *,
    force_sp: Optional[bool] = None,
    assess_uc_pages: Optional[bool] = None,
    probe_genie_mcp: Optional[bool] = None,
    genie_space_id: Optional[str] = None,
) -> None:
    """Record the per-request overrides for the current context.

    ``None`` for a flag means "no override" — the deployed default stands. A boolean
    overrides the matching toggle; a non-empty ``genie_space_id`` overrides the agent
    tested for answer quality (an empty/blank string is treated as no override).
    """
    _force_sp.set(force_sp if force_sp is None else bool(force_sp))
    _assess_uc_pages.set(assess_uc_pages if assess_uc_pages is None else bool(assess_uc_pages))
    _probe_genie_mcp.set(probe_genie_mcp if probe_genie_mcp is None else bool(probe_genie_mcp))
    gsid = genie_space_id.strip() if isinstance(genie_space_id, str) else genie_space_id
    _genie_space_id.set(gsid or None)


def clear_behavior_overrides() -> None:
    """Drop every override, so the deployed defaults apply again."""
    set_behavior_overrides()


def force_sp_override() -> Optional[bool]:
    """The per-request ``force_sp`` override, or ``None`` when unset."""
    return _force_sp.get()


def assess_uc_pages_override() -> Optional[bool]:
    """The per-request ``assess_uc_pages`` override, or ``None`` when unset."""
    return _assess_uc_pages.get()


def probe_genie_mcp_override() -> Optional[bool]:
    """The per-request ``probe_genie_mcp`` override, or ``None`` when unset."""
    return _probe_genie_mcp.get()


def genie_space_id_override() -> Optional[str]:
    """The per-request ``genie_space_id`` override, or ``None`` when unset."""
    return _genie_space_id.get()


def effective(override, default):
    """The effective value: the request ``override`` when set, else the ``default``."""
    return default if override is None else override

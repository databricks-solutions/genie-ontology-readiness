"""Per-request overrides for the assessment behavior flags (#190; shared with #192).

``force_sp``, ``assess_uc_pages`` and ``probe_genie_mcp`` are deploy-time defaults in
:mod:`server.config`, read as module constants at import. A programmatic request (the
assessment API, #190) — and the admin panel (#192) — may override any of them for the
duration of ONE run or call. Each override lives in a contextvar layered over the
deployed default: the *effective* value is the request override when set, else the
deployed default (``effective = request -> deployed default``).

Deliberately scoped to flags the assessment probes/identity actually consume.
``genie_space_id`` is NOT here: the deployed ``GENIE_SPACE_ID`` drives only the live
Genie *conversation* answer-quality demo (``genie_client`` / ``routes/genie``), while
the Genie pillar derives the agents it assesses from ``system.access.audit`` — so a
per-request ``genie_space_id`` would not change which agent the assessment tests. It
was dropped rather than advertised as a no-op (review of #190).

Scoped exactly like the OBO token (:data:`server.config._user_token`) and the
workspace filter (:mod:`server.workspace_filter`): the handler sets the overrides
before dispatching probes, and contextvars are copied into each probe task, so the
probes and the identity policy read the effective value with no change to their call
signatures.

Each consumer combines these overrides with the deployed default via
:func:`effective`, reading that default through the effective-config seam
(:mod:`server.effective_config`, #192) rather than this module reaching into
:mod:`server.config`. The seam reads the deployed default live from
:mod:`server.config` (admin override → env default), so the deployed defaults stay
patchable in place (``patch.object(config, "FORCE_SP", ...)``) and the import cycle
with :mod:`server.config` is avoided.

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


def set_behavior_overrides(
    *,
    force_sp: Optional[bool] = None,
    assess_uc_pages: Optional[bool] = None,
    probe_genie_mcp: Optional[bool] = None,
) -> None:
    """Record the per-request overrides for the current context.

    ``None`` for a flag means "no override" — the deployed default stands; a boolean
    overrides the matching toggle.
    """
    _force_sp.set(force_sp if force_sp is None else bool(force_sp))
    _assess_uc_pages.set(assess_uc_pages if assess_uc_pages is None else bool(assess_uc_pages))
    _probe_genie_mcp.set(probe_genie_mcp if probe_genie_mcp is None else bool(probe_genie_mcp))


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


def effective(override, default):
    """The effective value: the request ``override`` when set, else the ``default``."""
    return default if override is None else override

"""Admin settings API — view and edit the runtime-adjustable behavior settings
(issue #192).

``GET  /api/admin/settings`` returns the effective runtime settings (value + source
+ classification), the read-only deploy-time settings, and whether the caller may
edit and whether changes persist. ``PUT /api/admin/settings`` writes overrides for
runtime-adjustable keys: it validates each value, rejects unknown and deploy-time
keys, and is guarded by an admin check under the current identity model. Both read
the one effective-config seam, so UI, API, and the assessment run path stay
consistent.
"""

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends
from fastapi.responses import JSONResponse

from server import admin_settings, effective_config as ec
from server import lakebase_client
from server.config import USE_LAKEBASE, is_admin
from server.routes._shared import current_principal, list_available_models

logger = logging.getLogger(__name__)

router = APIRouter()

# Serialize the memory+store update so interleaved PUTs can't leave the effective
# value and the persisted/audited value disagreeing (the last writer wins for both).
_write_lock = asyncio.Lock()


async def _model_options() -> list[str]:
    """The workspace's live chat endpoints for the DEFAULT_MODEL select.

    Resolved OUTSIDE the write lock — model discovery is a (possibly slow) SDK call,
    and it has nothing to do with the effective-value/audit snapshot's consistency.
    """
    try:
        return [m["id"] for m in await list_available_models()]
    except Exception:
        return []


async def _consistent_snapshot(principal: str, persisted: Optional[bool]) -> dict:
    """The effective-value + audit view. MUST be called holding ``_write_lock`` so a
    concurrent PUT can't interleave between reading the audit rows and the effective
    values (which would describe one value with another's audit metadata).

    ``persisted`` is the ONE authoritative persistence signal the UI keys off. On a
    GET it is None and resolved from the real persistence-health probe (every
    effective override durably stored); on a PUT the caller passes the actual write
    result so a failed save never reads as "saved".
    """
    audit = {row["key"]: row for row in await admin_settings.load_rows()}
    if persisted is None:
        persisted = await admin_settings.persistence_ok()
    return {
        "can_edit": is_admin(principal),
        "persistence": {
            "lakebase_enabled": USE_LAKEBASE,
            "history_ready": lakebase_client.is_available(),
            # The single authoritative field: reflects ACTUAL write success (on a PUT)
            # or current persistence health (on a GET), not mere connection availability.
            "persisted": persisted,
        },
        "runtime_settings": ec.describe_runtime(audit),
        "deploy_time_settings": ec.describe_deploy_time(),
    }


@router.get("/admin/settings")
async def get_admin_settings(principal: str = Depends(current_principal)):
    """The effective runtime settings + read-only deploy-time settings + guards."""
    model_options = await _model_options()
    async with _write_lock:
        payload = await _consistent_snapshot(principal, persisted=None)
    payload["model_options"] = model_options
    return payload


@router.put("/admin/settings")
async def put_admin_settings(
    principal: str = Depends(current_principal),
    body: dict[str, Any] = Body(default=None),
):
    """Write runtime-adjustable overrides.

    Body: ``{"settings": {KEY: value, ...}}``. Rejects unknown/deploy-time keys and
    invalid values (400). Admin-only (403). Persists to Lakebase when available and
    always applies in memory so the change takes effect for the session; the
    response's ``persisted`` flag says whether it will survive a restart.
    """
    if not is_admin(principal):
        return JSONResponse(
            status_code=403,
            content={"error": "Only an administrator can change settings. "
                              "Ask an admin, or set GOR_ADMIN_PRINCIPALS for this deployment."},
        )

    settings = (body or {}).get("settings")
    if not isinstance(settings, dict) or not settings:
        return JSONResponse(
            status_code=400,
            content={"error": "Request body must be {\"settings\": {KEY: value, ...}} with at least one key."},
        )

    # Validate + coerce every key BEFORE applying any, so a bad key/value rejects the
    # whole write (no partial application) with an actionable message.
    coerced: dict[str, Any] = {}
    for key, value in settings.items():
        if ec.is_runtime_key(key):
            try:
                coerced[key] = ec.coerce(key, value)
            except ValueError as e:
                return JSONResponse(status_code=400, content={"error": f"Invalid value for {key}: {e}"})
        else:
            # Distinguish a deploy-time key (classified, not editable) from an unknown one.
            deploy_keys = {s["key"] for s in ec.describe_deploy_time()}
            if key in deploy_keys:
                reason = f"{key} is a deploy-time-only setting and cannot be changed at runtime."
            else:
                reason = f"Unknown setting: {key}."
            return JSONResponse(status_code=400, content={"error": reason})

    # Model discovery runs outside the lock (slow SDK call, unrelated to the snapshot).
    model_options = await _model_options()

    # Serialize memory+store together so concurrent PUTs stay consistent: the
    # effective value and the persisted/audited value always agree (last writer wins
    # for both). Apply in memory first (so the change takes effect even if
    # persistence is off), merging onto the current overrides, then persist.
    async with _write_lock:
        merged = ec.current_overrides()
        merged.update(coerced)
        ec.set_overrides(merged)
        try:
            write_ok = await admin_settings.save_overrides(coerced, updated_by=principal)
        except Exception as e:  # never crash on a persistence error
            logger.warning(f"admin settings persist failed: {e}")
            write_ok = False
        # The PUT's persisted status must reflect AGGREGATE persistence health, not
        # just this write: True only when this write succeeded AND every effective
        # override is durably stored (no outstanding unsaved key). ``persistence_ok``
        # already encodes both (save_overrides updated _unsaved_keys above), so PUT
        # and a later GET agree — a prior failed key keeps the panel degraded even
        # after an unrelated successful save.
        persisted = bool(write_ok) and await admin_settings.persistence_ok()
        # Build the response INSIDE the lock so its audit/value snapshot matches the
        # state this writer just committed, not one a concurrent writer overwrote.
        payload = await _consistent_snapshot(principal, persisted=persisted)

    payload["model_options"] = model_options
    payload["applied"] = sorted(coerced.keys())
    return payload

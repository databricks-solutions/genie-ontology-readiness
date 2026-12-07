"""The effective-config seam: admin override → deployed env default (issue #192).

Settings are module-level constants read from ``os.environ`` at import in
``config.py``. That makes them impossible to change without a redeploy. This module
is the ONE accessor the rest of the app reads the *runtime-adjustable* behavior
flags through, so UI, the admin API, the assessment run path, and (where it
applies) the MCP interface all agree on one effective value:

    effective value = admin override (if set) else the deployed env default

The deployed default is read LIVE from ``server.config`` (so tests that patch a
``config`` attribute still move the default, and a redeploy's new env still wins
when there is no override). Admin overrides live in memory here, loaded from
Lakebase at startup (``server.admin_settings``) and refreshed on every write, so
they survive sessions and redeploys. Deploy-time infra settings are NOT here —
they stay import-time constants in ``config.py``.

Pure/leaf-ish: ``server.config`` is imported lazily inside functions so this
module and ``config`` can reference each other without an import cycle.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Callable

logger = logging.getLogger(__name__)

# --- validation helpers -------------------------------------------------------------

_GENIE_SPACE_ID_RE = re.compile(r"^[0-9a-fA-F]{8,}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off", ""}

# Defensive rejection of credential/secret-shaped values in the free-text / identifier
# settings. These overrides are per-deployment operator data stored in the operator's
# own Lakebase (never committed to the repo), but an admin must not be able to paste a
# token into BRAND_NAME / a catalog name / the model id. The source patterns below are
# deliberately written so they never themselves match the repo compliance scan (the
# char-class follows the prefix, not a literal token body).
_SECRET_SHAPED = re.compile(
    "|".join([
        r"dapi[0-9a-f]{16,}",                 # Databricks PAT
        r"dkea[0-9a-f]{12,}",                 # Databricks OAuth
        r"ghp_[0-9A-Za-z]{20,}",              # GitHub classic token
        r"github_pat_[0-9A-Za-z_]{20,}",      # GitHub fine-grained token
        r"AKIA[0-9A-Z]{16}",                  # AWS access key id
        r"xox[baprs]-[0-9A-Za-z-]{10,}",      # Slack token
        r"AIza[0-9A-Za-z_-]{20,}",            # Google API key
        r"Bearer\s+[A-Za-z0-9._-]{20,}",      # Bearer <token>
        r"-----BEGIN [A-Z0-9 ]+KEY-----",     # PEM private-key block
    ])
)


def _reject_secret_shaped(value: str) -> None:
    """Raise if ``value`` looks like a credential/secret, so one can't be stored."""
    if _SECRET_SHAPED.search(value or ""):
        raise ValueError("value looks like a credential/secret and was rejected")


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    # Accept only the exact ints 0/1 — a stray numeric must not silently read as True.
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE:
            return True
        if v in _FALSE:
            return False
    raise ValueError("expected a boolean (true/false)")


def _coerce_catalogs(value: Any) -> list[str]:
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        raise ValueError("expected a list of catalog names")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError("catalog names must be strings")
        name = item.strip()
        if not name:
            continue
        # A catalog name is a UC identifier: keep stored overrides to a safe,
        # workspace-neutral token set (no secrets, no SQL, no whitespace).
        if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,254}$", name):
            raise ValueError(f"invalid catalog name: {name!r}")
        _reject_secret_shaped(name)
        if name not in out:
            out.append(name)
    return out


def _coerce_seconds(value: Any) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError("expected a number of seconds")
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("seconds must be a positive, finite number")
    return seconds


def _coerce_space_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a Genie space id string")
    v = value.strip()
    _reject_secret_shaped(v)
    if v and not _GENIE_SPACE_ID_RE.match(v):
        raise ValueError("Genie space id must be hexadecimal (8+ chars), or empty to disable")
    return v


def _coerce_model(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a model id string")
    v = value.strip()
    _reject_secret_shaped(v)
    if not v or not _MODEL_RE.match(v):
        raise ValueError("invalid model id")
    return v


def _coerce_brand(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a brand name string")
    v = value.strip()
    if not v:
        raise ValueError("brand name must not be empty")
    if len(v) > 100 or "\n" in v or "\r" in v:
        raise ValueError("brand name must be a single line, at most 100 chars")
    _reject_secret_shaped(v)
    return v


# --- the runtime-adjustable registry ------------------------------------------------
# Each setting: the admin-panel key, the ``server.config`` attribute that holds the
# deployed default, a coercer/validator, UI metadata, and whether it is security
# sensitive. The key set is the authority the admin API validates writes against.

class _Setting:
    def __init__(self, key: str, config_attr: str, type_: str, control: str,
                 coerce: Callable[[Any], Any], label: str, description: str,
                 sensitive: bool = False, options: str | None = None):
        self.key = key
        self.config_attr = config_attr
        self.type = type_
        self.control = control
        self.coerce = coerce
        self.label = label
        self.description = description
        self.sensitive = sensitive
        # ``options`` names a dynamic option source the API fills in (e.g. "models").
        self.options = options


RUNTIME_SETTINGS: tuple[_Setting, ...] = (
    _Setting(
        "FORCE_SP", "FORCE_SP", "bool", "toggle", _coerce_bool,
        "Force service-principal reads (SP-only mode)",
        "When on, every assessment read runs as the app service principal and "
        "on-behalf-of-user is never attempted — a single, viewer-independent "
        "workspace-wide score. Changes identity behavior; admin-only.",
        sensitive=True,
    ),
    _Setting(
        "ASSESS_UC_PAGES", "ASSESS_UC_PAGES", "bool", "toggle", _coerce_bool,
        "Assess UC Knowledge Pages",
        "Opt-in extra Domains & Stewardship signal. When off the app makes no Pages "
        "API calls. Needs account-level MANAGE DISCOVER on the app service principal.",
    ),
    _Setting(
        "PROBE_GENIE_MCP", "PROBE_GENIE_MCP", "bool", "toggle", _coerce_bool,
        "Run the live Genie-MCP answer-quality probe",
        "Opt-in, diagnostic-only probe in the deferred Genie phase. Never changes the "
        "score. Needs the genie user scope and the Genie managed-MCP preview.",
    ),
    _Setting(
        "GENIE_ALLOW_SP_FALLBACK", "GENIE_ALLOW_SP_FALLBACK", "bool", "toggle", _coerce_bool,
        "Allow service-principal fallback for Genie reads",
        "When no viewer token is forwarded, whether the Genie answer-quality test may "
        "fall back to the app service principal. Off makes the app decline instead. "
        "Changes identity behavior; admin-only.",
        sensitive=True,
    ),
    _Setting(
        "GENIE_SPACE_ID", "GENIE_SPACE_ID", "str", "text", _coerce_space_id,
        "Genie agent (space id) for the answer-quality test",
        "The Genie space the pillar-5 answer-quality test runs against. Leave empty to "
        "disable the test. A hexadecimal space id.",
    ),
    _Setting(
        "ASSESS_CATALOGS", "ASSESS_CATALOGS", "list", "catalogs", _coerce_catalogs,
        "Default assessment catalog scope",
        "The default set of catalogs an assessment covers when the user picks none. "
        "Empty means all catalogs the identity can see (excluding system/internal).",
    ),
    _Setting(
        "GOR_MAX_RUN_SECONDS", "MAX_RUN_SECONDS", "float", "number", _coerce_seconds,
        "Maximum assessment run time (seconds)",
        "Hard cap on one background assessment run. A very large metastore can take "
        "most of an hour to scan; the default is 3 hours.",
    ),
    _Setting(
        "DEFAULT_MODEL", "DEFAULT_MODEL", "str", "model", _coerce_model,
        "Default Plan/Chat model",
        "The Foundation Model API endpoint used by default for the Plan and Assistant "
        "surfaces. Verified against the workspace's live serving endpoints.",
        options="models",
    ),
    _Setting(
        "BRAND_NAME", "BRAND_NAME", "str", "text", _coerce_brand,
        "Brand name",
        "The brand shown in the app header and help. Default is Databricks.",
    ),
)

_BY_KEY: dict[str, _Setting] = {s.key: s for s in RUNTIME_SETTINGS}

# In-memory admin overrides, already coerced to typed Python values. Loaded from
# Lakebase at startup and refreshed on write. Empty by default (tests start clean).
_overrides: dict[str, Any] = {}


def runtime_keys() -> tuple[str, ...]:
    return tuple(_BY_KEY.keys())


def is_runtime_key(key: str) -> bool:
    return key in _BY_KEY


def _deployed_default(setting: _Setting) -> Any:
    import server.config as config
    value = getattr(config, setting.config_attr)
    # ASSESS_CATALOGS is a mutable module list; hand back a copy so callers can't
    # mutate the deployed default in place.
    if isinstance(value, list):
        return list(value)
    return value


def get(key: str) -> Any:
    """The effective value for ``key``: the admin override if set, else the
    deployed default read live from ``server.config``."""
    setting = _BY_KEY.get(key)
    if setting is None:
        raise KeyError(key)
    if key in _overrides:
        return _overrides[key]
    return _deployed_default(setting)


def source(key: str) -> str:
    """"override" when an admin override is in effect for ``key``, else "default"."""
    return "override" if key in _overrides else "default"


def coerce(key: str, value: Any) -> Any:
    """Validate + coerce a candidate override value for ``key``.

    Raises ``KeyError`` for an unknown/non-runtime key and ``ValueError`` for a
    value that fails the setting's validation.
    """
    setting = _BY_KEY.get(key)
    if setting is None:
        raise KeyError(key)
    return setting.coerce(value)


# --- typed accessors the consumers call ---------------------------------------------

def force_sp() -> bool:
    return bool(get("FORCE_SP"))


def assess_uc_pages() -> bool:
    return bool(get("ASSESS_UC_PAGES"))


def probe_genie_mcp() -> bool:
    return bool(get("PROBE_GENIE_MCP"))


def genie_allow_sp_fallback() -> bool:
    return bool(get("GENIE_ALLOW_SP_FALLBACK"))


def genie_space_id() -> str:
    return str(get("GENIE_SPACE_ID"))


def assess_catalogs() -> list[str]:
    return list(get("ASSESS_CATALOGS"))


def max_run_seconds() -> float:
    return float(get("GOR_MAX_RUN_SECONDS"))


def default_model() -> str:
    return str(get("DEFAULT_MODEL"))


def brand_name() -> str:
    return str(get("BRAND_NAME"))


# --- override lifecycle -------------------------------------------------------------

def set_overrides(overrides: dict[str, Any]) -> None:
    """Replace the in-memory overrides with coerced values for known runtime keys.

    Unknown keys are dropped (not raised): a stored row for a setting that no longer
    exists, or a value that fails validation, must not stop the app from reading the
    rest. Each surviving value is coerced so accessors always return typed values.
    """
    clean: dict[str, Any] = {}
    for key, value in (overrides or {}).items():
        if key not in _BY_KEY:
            logger.warning("ignoring stored admin override for unknown key %r", key)
            continue
        try:
            clean[key] = _BY_KEY[key].coerce(value)
        except Exception as e:
            logger.warning("ignoring invalid stored admin override for %r: %s", key, e)
    _overrides.clear()
    _overrides.update(clean)


def clear_overrides() -> None:
    _overrides.clear()


def current_overrides() -> dict[str, Any]:
    """A copy of the in-memory overrides (typed values), for inspection/tests."""
    return dict(_overrides)


def describe_runtime(audit: dict[str, dict] | None = None) -> list[dict]:
    """The runtime-adjustable settings for the admin API GET.

    One entry per setting with its effective value, deployed default, source
    (override vs default), UI metadata, and — when an override is in effect — who
    last changed it and when (from ``audit``, keyed by setting key).
    """
    audit = audit or {}
    out = []
    for s in RUNTIME_SETTINGS:
        src = source(s.key)
        entry = {
            "key": s.key,
            "label": s.label,
            "description": s.description,
            "type": s.type,
            "control": s.control,
            "sensitive": s.sensitive,
            "options": s.options,
            "value": get(s.key),
            "default": _deployed_default(s),
            "source": src,
        }
        if src == "override":
            meta = audit.get(s.key) or {}
            entry["updated_by"] = meta.get("updated_by")
            entry["updated_at"] = meta.get("updated_at")
        out.append(entry)
    return out


def _present(env_name: str) -> str:
    import os
    return "set" if (os.environ.get(env_name, "").strip()) else "not set"


def describe_deploy_time() -> list[dict]:
    """The deploy-time-only (infra/auth/resource) settings, shown read-only with a
    rationale. Values are display-safe — no secrets or tokens are ever included,
    only presence ("set"/"not set") or non-sensitive scalars.
    """
    import os
    import server.config as config

    scopes = "sql, genie (declared in databricks.yml)"
    return [
        {"key": "USE_LAKEBASE", "label": "Lakebase history enabled",
         "value": str(config.USE_LAKEBASE).lower(),
         "rationale": "History persistence is wired by the lakebase-db resource and deploy env; "
                      "changing it at runtime could detach or move the history database."},
        {"key": "LAKEBASE_HOST", "label": "Lakebase host", "value": _present("LAKEBASE_HOST"),
         "rationale": "Bound from the lakebase-db resource at deploy time."},
        {"key": "LAKEBASE_ENDPOINT_NAME", "label": "Lakebase endpoint", "value": _present("LAKEBASE_ENDPOINT_NAME"),
         "rationale": "Resolved from the lakebase-db resource at deploy time."},
        {"key": "LAKEBASE_DATABASE", "label": "Lakebase database", "value": _present("LAKEBASE_DATABASE"),
         "rationale": "The Postgres database name is resolved at deploy time."},
        {"key": "LAKEBASE_USER", "label": "Lakebase user", "value": _present("LAKEBASE_USER"),
         "rationale": "The app service principal's Postgres role, set at deploy time."},
        {"key": "LAKEBASE_INSTANCE_NAME", "label": "Lakebase instance", "value": _present("LAKEBASE_INSTANCE_NAME"),
         "rationale": "Provisioned-instance name, set at deploy time (Autoscaling resolves it)."},
        {"key": "LAKEBASE_SSL_MODE", "label": "Lakebase SSL mode",
         "value": os.environ.get("LAKEBASE_SSL_MODE", "").strip() or "default",
         "rationale": "Connection security for the history database; infra, not behavior."},
        {"key": "WAREHOUSE_ID", "label": "SQL warehouse", "value": _present("DATABRICKS_WAREHOUSE_ID"),
         "rationale": "Bound from the sql-warehouse resource at deploy time."},
        {"key": "WORKSPACE_ID", "label": "Workspace id", "value": config.WORKSPACE_ID or "(from runtime)",
         "rationale": "Identifies the workspace for deep links; injected by the Apps runtime."},
        {"key": "DATABRICKS_HOST", "label": "Workspace host", "value": _present("DATABRICKS_HOST"),
         "rationale": "The workspace URL, injected by the runtime; constant for the deployment."},
        {"key": "DATABRICKS_APP_PORT", "label": "App port", "value": _present("DATABRICKS_APP_PORT"),
         "rationale": "The port the app binds, assigned by the Apps runtime — infra, not behavior."},
        {"key": "RESOURCE_BINDINGS", "label": "Resource bindings", "value": "sql-warehouse, lakebase-db",
         "rationale": "SQL warehouse + Lakebase resources are declared in databricks.yml / the Apps UI "
                      "and applied at deploy time."},
        {"key": "USER_API_SCOPES", "label": "User API scopes", "value": scopes,
         "rationale": "On-behalf-of-user scopes are applied on app create and declared in databricks.yml."},
        {"key": "MAX_REQUEST_BYTES", "label": "Max request size (bytes)",
         "value": os.environ.get("MAX_REQUEST_BYTES", "").strip() or "default",
         "rationale": "A transport guardrail enforced by middleware at startup."},
        {"key": "GOR_VERSION", "label": "App version", "value": os.environ.get("GOR_VERSION", "").strip() or "(from VERSION)",
         "rationale": "The running release, pinned at build/deploy time."},
        {"key": "CLOUD", "label": "Cloud", "value": config.get_cloud_provider() or "unknown",
         "rationale": "Detected from the workspace host; constant for the deployment."},
        {"key": "GOR_ADMIN_PRINCIPALS", "label": "Admin allowlist", "value": f"{len(config.ADMIN_PRINCIPALS)} configured",
         "rationale": "Who may edit these settings. Deploy-time-only on purpose, so the panel can never "
                      "widen who administers it (no privilege-escalation path). Count shown, not the emails."},
        {"key": "DATABRICKS_TOKEN", "label": "Direct token", "value": _present("DATABRICKS_TOKEN"),
         "rationale": "A secret credential — never editable or shown; presence only."},
    ]


async def reload_from_store() -> None:
    """Load persisted admin overrides from Lakebase into memory. Never raises."""
    try:
        from server.admin_settings import load_overrides
        stored = await load_overrides()
        set_overrides(stored)
        if stored:
            logger.info("loaded %d admin setting override(s) from Lakebase", len(stored))
    except Exception as e:
        logger.warning("could not load admin overrides (%s); using deployed defaults", type(e).__name__)

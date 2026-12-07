"""Genie Conversation API client.

Phase 4 of the #60 SDK migration. The start-conversation / send-message / poll /
fetch-result calls used to hand-roll ``aiohttp`` against ``/api/2.0/genie/...``;
they now go through a ``databricks-sdk`` ``WorkspaceClient`` (built by
``sdk_client`` for the resolved identity) using its low-level ``api_client.do`` so
the intricate conversation/attachment/query-result JSON contracts and the poll
loop are preserved byte-for-byte while auth, retries and user-agent become the
SDK's. Each read runs off the event loop under ``_suppress_sdk_body_logging``
(``async_call_protected``) because a Genie answer carries warehouse ROWS back —
sensitive data the SDK transport would otherwise DEBUG-log (CWE-532).

The OBO-first / SP-fallback *decision* is delegated to the shared
``identity.run_obo_with_sp_fallback`` helper (reused by the SQL path), parameterized
for Genie's exact semantics: the SP is a candidate only when
``GENIE_ALLOW_SP_FALLBACK`` is set, the fallback trigger is a 401/403 (the SDK's
``Unauthenticated`` / ``PermissionDenied``), and when no identity can serve the
read the caller gets the actionable ``GenieIdentityUnavailable`` (→ 403 guidance)
rather than an opaque error — identical to the previous hand-rolled walk.
"""

import asyncio
import hashlib
import logging

from databricks.sdk.errors import PermissionDenied, Unauthenticated

from server.effective_config import genie_allow_sp_fallback, genie_space_id
from server.identity import run_obo_with_sp_fallback
from server.sdk_client import async_call_protected, workspace_client

logger = logging.getLogger(__name__)

# Genie questions are free text typed against the customer's own warehouse, so a
# question can quote values from the data itself. The text is therefore treated as
# sensitive: log a stable digest for correlation and its length, never the content
# (CWE-532). An audit trail needs to identify the request, not copy its contents.
_QUESTION_DIGEST_LEN = 12

# How long (wall-clock) to poll one Genie message before giving up. Matches the old
# aiohttp path's 90 s budget with a 2 s poll interval.
_GENIE_POLL_TIMEOUT_SECONDS = 90
_GENIE_POLL_INTERVAL_SECONDS = 2

# Per-request HTTP timeout for the Genie SDK client. The old aiohttp path bounded each
# call at connect=10 s / sock_read=60 s; the SDK exposes a single per-request timeout,
# so use the dominant 60 s read bound. Without this the client would fall back to the
# factory default and a stalled Genie upstream could pin a worker/connection (CWE-400);
# the 2 s poll interval + 90 s loop counter are NOT a per-request limit.
_GENIE_HTTP_TIMEOUT_SECONDS = 60


def _question_ref(content: str) -> str:
    """A short, stable, non-reversible reference for one question."""
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()[:_QUESTION_DIGEST_LEN]


# A conversation must stay pinned to the Genie space it was STARTED against, even if
# an admin changes the effective GENIE_SPACE_ID mid-flight (#192). The space is
# captured at start-conversation and reused for that conversation's follow-up
# messages, polling and result fetches — routing an existing conversation/message id
# to a different space would be wrong. Bounded + FIFO-evicted (these are ephemeral
# answer-quality tests), so it can't grow without limit.
_conversation_space: dict[str, str] = {}
_CONVERSATION_SPACE_MAX = 500


def _remember_conversation_space(conversation_id: str, space: str) -> None:
    if not conversation_id:
        return
    if conversation_id not in _conversation_space and len(_conversation_space) >= _CONVERSATION_SPACE_MAX:
        # Evict the oldest entry (insertion order) to bound memory.
        _conversation_space.pop(next(iter(_conversation_space)), None)
    _conversation_space[conversation_id] = space


def _space_for_conversation(conversation_id: str) -> str:
    """The space a conversation was started against.

    Raises ``GenieConversationExpired`` when it isn't known (evicted, or started
    before this process) — we must NOT guess the current effective space, because an
    admin may have changed it since, which would route this conversation's ids to the
    wrong space (#192)."""
    space = _conversation_space.get(conversation_id)
    if not space:
        raise GenieConversationExpired(GENIE_CONVERSATION_EXPIRED)
    return space


#: Shown to the caller when the Genie test cannot run at all. Fixed text — it
#: carries no upstream detail, so it is safe to return verbatim.
GENIE_IDENTITY_REQUIRED = (
    "The Genie test could not run. It runs on-behalf-of you where the workspace allows it, "
    "and this deployment has the app service principal fallback switched off. Ask a workspace "
    "admin to enable user authorization for this app with a Genie API scope."
)


class GenieIdentityUnavailable(Exception):
    """No identity is available to make a Genie call."""


#: Returned when a follow-up targets a conversation the app can no longer route. Fixed
#: text, safe to return verbatim.
GENIE_CONVERSATION_EXPIRED = (
    "This Genie conversation is no longer active — the app restarted or the conversation "
    "expired. Start a new question to continue."
)


class GenieConversationExpired(Exception):
    """A follow-up references a conversation whose Genie space is no longer known.

    The space a conversation was started against is tracked in-process and is lost on
    a restart or once evicted. Rather than silently routing the follow-up to the
    CURRENT effective space (which an admin may have changed), the follow-up is
    rejected so a message/conversation id is never sent to the wrong space (#192).
    """


def _is_genie_authz_error(exc: BaseException) -> bool:
    """True for a 401/403 rejection — the only failure the next Genie identity could
    cover. The SDK raises ``Unauthenticated`` (401) / ``PermissionDenied`` (403) for
    those; any other error (a 500, a bad request) is NOT retried as another identity,
    exactly as the old hand-rolled walk only continued on 401/403."""
    return isinstance(exc, (PermissionDenied, Unauthenticated))


async def _genie_do(wc, method: str, path: str, *, body: dict | None = None):
    """One Genie REST call through the SDK transport, off the event loop and under
    the CWE-532 body-logging guard (a Genie response carries warehouse rows)."""
    def _call():
        return wc.api_client.do(method, path, body=body)
    return await async_call_protected(_call)


async def _post_with_identity(path: str, payload: dict) -> tuple[dict, object, str]:
    """POST to the Genie API as the best identity the workspace accepts, via the SDK.

    Returns ``(response_json, workspace_client, identity)`` — the caller reuses the
    SAME client for polling so the whole exchange runs as one identity. ``identity``
    is ``"obo"`` or ``"service_principal"``.

    Identity policy (OBO-first, SP only if ``GENIE_ALLOW_SP_FALLBACK``, fall back on
    a 401/403, else ``GenieIdentityUnavailable``) is the shared helper's — the Genie
    path only supplies its knobs and captures which identity actually served the POST.
    """
    holder: dict = {}

    async def attempt(force_sp: bool) -> dict:
        wc = await workspace_client(force_sp=force_sp, http_timeout_seconds=_GENIE_HTTP_TIMEOUT_SECONDS)
        holder["wc"] = wc
        holder["identity"] = "service_principal" if force_sp else "obo"
        return await _genie_do(wc, "POST", path, body=payload)

    result = await run_obo_with_sp_fallback(
        attempt,
        authz_error=_is_genie_authz_error,
        allow_sp_fallback=genie_allow_sp_fallback(),
        sp_unavailable=lambda: GenieIdentityUnavailable(GENIE_IDENTITY_REQUIRED),
    )
    identity = holder["identity"]
    if identity == "service_principal":
        logger.warning(
            "Genie answer served by the app service principal — it reflects the "
            "service principal's data access, not the viewer's"
        )
    return result, holder["wc"], identity


async def start_conversation(content: str) -> dict:
    """Start a new Genie conversation.

    POST /api/2.0/genie/spaces/{space_id}/start-conversation
    Then poll for result.
    """
    # Capture the effective space ONCE at the start and reuse it for this whole
    # conversation, so a mid-flight admin change can't reroute it (#192).
    space = genie_space_id()
    path = f"/api/2.0/genie/spaces/{space}/start-conversation"
    payload = {"content": content}

    logger.info("Starting Genie conversation: question=%s len=%d",
                _question_ref(content), len(content or ""))

    result, wc, identity = await _post_with_identity(path, payload)

    conversation_id = result.get("conversation_id")
    message_id = result.get("message_id")

    if not conversation_id or not message_id:
        raise Exception("Genie API response was missing conversation_id or message_id")

    _remember_conversation_space(conversation_id, space)
    logger.info(f"Genie conversation started: conv={conversation_id}, msg={message_id}")

    # Poll until the message is completed
    message_result = await _poll_message(wc, space, conversation_id, message_id)

    return {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "ran_as": identity,
        "result": _extract_result(message_result),
    }


async def send_message(conversation_id: str, content: str) -> dict:
    """Send a follow-up message in an existing Genie conversation.

    POST /api/2.0/genie/spaces/{space_id}/conversations/{conv_id}/messages
    Then poll for result.
    """
    # Reuse the space this conversation was started against (not the current
    # effective one), so a mid-conversation admin change can't reroute it (#192).
    space = _space_for_conversation(conversation_id)
    path = (
        f"/api/2.0/genie/spaces/{space}"
        f"/conversations/{conversation_id}/messages"
    )
    payload = {"content": content}

    logger.info("Sending Genie message in conv=%s: question=%s len=%d",
                conversation_id, _question_ref(content), len(content or ""))

    result, wc, identity = await _post_with_identity(path, payload)

    message_id = result.get("id") or result.get("message_id")

    if not message_id:
        raise Exception("Genie API response was missing message_id")

    logger.info(f"Genie message sent: msg={message_id}")

    # Poll until the message is completed
    message_result = await _poll_message(wc, space, conversation_id, message_id)

    return {
        "message_id": message_id,
        "ran_as": identity,
        "result": _extract_result(message_result),
    }


async def _poll_message(
    wc,
    space: str,
    conversation_id: str,
    message_id: str,
    timeout_seconds: int = _GENIE_POLL_TIMEOUT_SECONDS,
) -> dict:
    """Poll a Genie message until status is COMPLETED or FAILED.

    ``space`` is the space the conversation was started against, threaded through so
    every call in one exchange targets the same space (#192)."""
    path = (
        f"/api/2.0/genie/spaces/{space}"
        f"/conversations/{conversation_id}/messages/{message_id}"
    )

    elapsed = 0

    while elapsed < timeout_seconds:
        await asyncio.sleep(_GENIE_POLL_INTERVAL_SECONDS)
        elapsed += _GENIE_POLL_INTERVAL_SECONDS

        try:
            result = await _genie_do(wc, "GET", path)
        except Exception as e:
            # Keep polling on transient errors (matches the old non-200 → continue).
            logger.warning(f"Genie poll error ({type(e).__name__}); retrying")
            continue

        status = result.get("status", "")

        logger.info(f"Genie poll: msg={message_id}, status={status}, elapsed={elapsed}s")

        if status == "COMPLETED":
            # Check if there's a query attachment that needs result fetching
            result = await _fetch_query_results_if_needed(
                wc, space, conversation_id, message_id, result
            )
            return result
        elif status in ("FAILED", "CANCELLED"):
            logger.error("Genie query failed: %s", result.get("error", "unknown error"))
            raise Exception("The Genie query failed.")
        # Otherwise keep polling (SUBMITTED, IN_PROGRESS, EXECUTING_QUERY, etc.)

    raise Exception(f"Genie message timed out after {timeout_seconds} seconds")


async def _fetch_query_results_if_needed(
    wc,
    space: str,
    conversation_id: str,
    message_id: str,
    message: dict,
) -> dict:
    """If the message has a query attachment, fetch results by attachment_id.

    ``space`` is the conversation's pinned space (#192)."""
    attachments = message.get("attachments", [])

    for attachment in attachments:
        if "query" in attachment:
            attachment_id = attachment.get("id") or attachment.get("attachment_id")
            if not attachment_id:
                logger.warning("Query attachment has no attachment_id, cannot fetch results")
                continue

            logger.info(f"Fetching query result for attachment_id={attachment_id}")

            # Use the get_message_query_result_by_attachment endpoint
            result_path = (
                f"/api/2.0/genie/spaces/{space}"
                f"/conversations/{conversation_id}"
                f"/messages/{message_id}"
                f"/query-result/{attachment_id}"
            )
            try:
                result_data = await _genie_do(wc, "GET", result_path)
                # The response has a statement_response with manifest and result
                statement_response = result_data.get("statement_response", {})
                manifest = statement_response.get("manifest", {})
                schema = manifest.get("schema", {})
                columns = schema.get("columns", [])
                result_obj = statement_response.get("result", {})
                data_array = result_obj.get("data_array", [])

                logger.info(
                    f"Fetched query result by attachment: "
                    f"{len(columns)} columns, {len(data_array)} rows"
                )

                # Build result in the format _extract_result expects
                attachment["query"]["result"] = {
                    "columns": [{"name": c.get("name", f"col_{i}")} for i, c in enumerate(columns)],
                    "data_array": data_array,
                }
            except Exception as e:
                logger.warning(f"Error fetching query result by attachment: {type(e).__name__}")

    return message


def _extract_result(message: dict) -> dict:
    """Extract structured result from a Genie message response."""
    attachments = message.get("attachments", [])
    status = message.get("status", "UNKNOWN")

    result: dict = {
        "status": status,
        "text": None,
        "sql": None,
        "description": None,
        "columns": [],
        "rows": [],
    }

    for attachment in attachments:
        # Text attachment
        if "text" in attachment:
            text_content = attachment["text"]
            if isinstance(text_content, dict):
                result["text"] = text_content.get("content", "")
            else:
                result["text"] = str(text_content)

        # Query attachment
        if "query" in attachment:
            query_obj = attachment["query"]
            if isinstance(query_obj, dict):
                result["sql"] = query_obj.get("query", "")
                result["description"] = query_obj.get("description", "")
                # The query result may have columns and data
                query_result = query_obj.get("result")
                if query_result:
                    columns = query_result.get("columns", [])
                    result["columns"] = [
                        c.get("name", f"col_{i}") for i, c in enumerate(columns)
                    ]
                    data_array = query_result.get("data_array", [])
                    # Convert to list of dicts
                    rows = []
                    for row_data in data_array:
                        row = {}
                        for i, col in enumerate(result["columns"]):
                            row[col] = row_data[i] if i < len(row_data) else None
                        rows.append(row)
                    result["rows"] = rows[:100]  # Cap at 100 rows for the UI

    # If we got nothing useful, create a generic response
    if not result["text"] and not result["sql"] and not result["description"]:
        result["text"] = "I processed your request but have no specific output to display."

    return result

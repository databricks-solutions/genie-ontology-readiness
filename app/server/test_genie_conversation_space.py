"""A Genie conversation stays pinned to the space it was started against (#192).

A mid-conversation admin change of the effective GENIE_SPACE_ID must not reroute an
existing conversation, and a follow-up on an unknown/evicted/forgotten conversation
must be REJECTED rather than silently routed to the current space.
"""
import asyncio

import pytest

from server import genie_client


@pytest.fixture(autouse=True)
def _clear_map():
    genie_client._conversation_space.clear()
    yield
    genie_client._conversation_space.clear()


def test_start_conversation_pins_the_effective_space(monkeypatch):
    monkeypatch.setattr(genie_client, "genie_space_id", lambda: "spaceStart")

    async def fake_post(path, payload):
        assert "/spaces/spaceStart/" in path
        return ({"conversation_id": "c1", "message_id": "m1"}, object(), "obo")

    async def fake_poll(wc, space, conversation_id, message_id, **kw):
        assert space == "spaceStart"
        return {"attachments": []}

    monkeypatch.setattr(genie_client, "_post_with_identity", fake_post)
    monkeypatch.setattr(genie_client, "_poll_message", fake_poll)

    asyncio.run(genie_client.start_conversation("q"))
    assert genie_client._conversation_space.get("c1") == "spaceStart"


def test_follow_up_uses_the_pinned_space_even_after_an_admin_change(monkeypatch):
    genie_client._remember_conversation_space("c9", "spaceZ")
    seen = {}

    async def fake_post(path, payload):
        seen["path"] = path
        return ({"id": "m2"}, object(), "obo")

    async def fake_poll(wc, space, conversation_id, message_id, **kw):
        seen["poll_space"] = space
        return {"attachments": []}

    monkeypatch.setattr(genie_client, "_post_with_identity", fake_post)
    monkeypatch.setattr(genie_client, "_poll_message", fake_poll)
    # The admin changed the effective space AFTER the conversation started.
    monkeypatch.setattr(genie_client, "genie_space_id", lambda: "DIFFERENT")

    asyncio.run(genie_client.send_message("c9", "follow up"))
    assert "/spaces/spaceZ/" in seen["path"]        # pinned, not the current effective space
    assert seen["poll_space"] == "spaceZ"


def test_follow_up_on_unknown_conversation_is_rejected_not_rerouted(monkeypatch):
    # Never seen → reject, and crucially never fall back to the current space.
    monkeypatch.setattr(genie_client, "genie_space_id", lambda: "CURRENT")

    async def fail_post(path, payload):  # must never be reached
        raise AssertionError("must not POST for an unknown conversation")

    monkeypatch.setattr(genie_client, "_post_with_identity", fail_post)
    with pytest.raises(genie_client.GenieConversationExpired):
        asyncio.run(genie_client.send_message("never-seen", "q"))


def test_follow_up_on_evicted_conversation_is_rejected(monkeypatch):
    genie_client._remember_conversation_space("old", "spaceOld")
    # Overflow the bounded map so the oldest entry is evicted.
    for i in range(genie_client._CONVERSATION_SPACE_MAX):
        genie_client._remember_conversation_space(f"filler-{i}", "spaceNew")
    assert "old" not in genie_client._conversation_space

    async def fail_post(path, payload):
        raise AssertionError("must not POST for an evicted conversation")

    monkeypatch.setattr(genie_client, "_post_with_identity", fail_post)
    with pytest.raises(genie_client.GenieConversationExpired):
        asyncio.run(genie_client.send_message("old", "q"))


def test_genie_message_route_maps_expired_conversation_to_409(monkeypatch):
    # The /api/genie/message route translates GenieConversationExpired to HTTP 409.
    from server.routes import genie as genie_route

    genie_client._conversation_space.clear()
    monkeypatch.setattr(genie_route, "genie_space_id", lambda: "abcdef12")  # space configured
    req = genie_route.GenieMessageRequest(conversation_id="unknown", content="q")
    resp = asyncio.run(
        genie_route.genie_message(req, principal="p", x_forwarded_access_token=None)
    )
    assert resp.status_code == 409

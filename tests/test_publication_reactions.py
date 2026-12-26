import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import publication_reactions
import recurring_messages_addon as recurring


@pytest.mark.asyncio
async def test_bridge_sends_the_confirmed_post_and_publisher(monkeypatch):
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "successful_reactions": 7})

    client = httpx.AsyncClient(transport=httpx.MockTransport(receive))
    monkeypatch.setattr(publication_reactions.httpx, "AsyncClient", lambda **_: client)
    publisher = SimpleNamespace(_get_bot=Mock(return_value={"telegram_id": "1234567"}))
    reactions = publication_reactions.PublicationReactions(publisher, "https://example.com/reactions", "test")
    automation = {"telegram_bot_key": "publicador"}

    reactions.enqueue(-12345, "11", automation)
    await reactions.task

    publisher._get_bot.assert_called_once_with(automation)
    assert requests[0].headers["X-Rocfort-Reaction-Token"] == "test"
    assert json.loads(requests[0].content) == {
        "chat_id": "-12345", "message_id": 11, "publisher_bot_id": "1234567", "source": "rocfort",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["bot", "session"])
async def test_only_bot_recurrences_notify_grv(transport):
    worker = SimpleNamespace(publication_reactions=Mock(), lovable_request=AsyncMock())
    state = {"last_message_id": "55", "last_sent_at": 100, "next_run_at": 1000}
    item = {"id": "example", "transport": transport}

    await recurring.report_after_send(worker, None, item, state, "primary", "-12345", False)

    if transport == "bot":
        worker.publication_reactions.enqueue.assert_called_once_with("-12345", "55", item)
    else:
        worker.publication_reactions.enqueue.assert_not_called()
    worker.lovable_request.assert_awaited_once()

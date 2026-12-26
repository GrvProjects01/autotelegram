from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.errors import MessageNotModifiedError
from telethon.tl.types import InputPeerChat

import recurring_messages_addon as recurring
from publication_reactions import PublicationReactions


@pytest.mark.asyncio
async def test_reacts_to_confirmed_id_with_configured_bot_only():
    bot = {"client": AsyncMock()}
    publisher = SimpleNamespace(
        bots={"moderacao": bot},
        _get_bot=Mock(return_value=bot),
        _resolve_destination=AsyncMock(return_value=InputPeerChat(12345)),
    )
    reactions = PublicationReactions(publisher, '{"-12345":{"bot":"moderacao","emoji":"🔥"}}')
    reactions.enqueue(-98765, 10)
    assert reactions.task is None

    reactions.enqueue(-12345, "11")
    await reactions.task

    publisher._get_bot.assert_called_once_with(explicit_key="moderacao")
    publisher._resolve_destination.assert_awaited_once_with(bot, "-12345")
    request = bot["client"].await_args.args[0]
    assert request.peer.chat_id == 12345
    assert request.msg_id == 11
    assert [reaction.emoticon for reaction in request.reaction] == ["🔥"]


@pytest.mark.asyncio
async def test_reaction_error_does_not_interrupt_later_messages(capsys):
    publisher = SimpleNamespace(bots={"moderacao": {}})
    reactions = PublicationReactions(publisher, '{"-12345":{"bot":"moderacao","emoji":"🔥"}}')
    reactions._send = AsyncMock(side_effect=[MessageNotModifiedError(None), RuntimeError(), None])

    for message_id in range(11, 14):
        reactions.enqueue(-12345, message_id)
    await reactions.task

    assert [call.args[1] for call in reactions._send.await_args_list] == [11, 12, 13]
    output = capsys.readouterr().out
    assert "Já aplicada dest=-12345 msg=11" in output
    assert "Falha dest=-12345 msg=12" in output
    assert "OK dest=-12345 msg=13" in output


@pytest.mark.asyncio
async def test_recurring_reaction_is_scheduled_once_for_the_new_message():
    worker = SimpleNamespace(publication_reactions=Mock(), lovable_request=AsyncMock())
    state = {"last_message_id": "55", "last_sent_at": 100, "next_run_at": 1000}

    await recurring.report_after_send(worker, None, {"id": "example"}, state, "primary", "-12345", False)

    worker.publication_reactions.enqueue.assert_called_once_with("-12345", "55")
    worker.lovable_request.assert_awaited_once()

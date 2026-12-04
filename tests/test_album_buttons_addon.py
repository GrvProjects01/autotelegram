import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from album_buttons_addon import publish_album_buttons, publish_bot_album


def test_bot_uploads_album_with_its_caption_then_replies_to_confirmed_media(tmp_path):
    media = [SimpleNamespace(id=11), SimpleNamespace(id=12)]
    post = [SimpleNamespace(id=21, media=True), SimpleNamespace(id=22, media=True)]
    sender = SimpleNamespace(send_file=AsyncMock(return_value=post))
    publisher = SimpleNamespace(
        _get_bot=lambda _: {"client": sender},
        _resolve_destination=AsyncMock(return_value="peer"),
        send_text=AsyncMock(return_value=SimpleNamespace(id=23)),
        has_buttons=lambda _: True,
    )
    worker = SimpleNamespace(
        client=AsyncMock(),
        button_publisher=publisher,
        remember_self_published=AsyncMock(),
    )
    config = {"buttons": [{"text": "VIP", "url": "https://example.com"}]}

    async def download(_, msg, __):
        directory = tmp_path / str(msg.id)
        directory.mkdir()
        path = directory / "test.jpg"
        path.write_bytes(b"demo")
        return str(directory), str(path)

    async def run():
        with patch("album_buttons_addon._download_media_checked", download):
            sent = await publish_bot_album(worker, "dest", media, ["Caption", ""], [[], []], config)
        publisher.send_text.assert_not_awaited()
        await publish_album_buttons(worker, "dest", sent[0], config)

    asyncio.run(run())
    sender.send_file.assert_awaited_once()
    assert sender.send_file.await_args.kwargs["caption"] == ["Caption", ""]
    reply = publisher.send_text.await_args.kwargs
    assert reply["automation"]["_reply_to_message_id"] == 21
    assert reply["automation"]["buttons"] == config["buttons"]
    assert reply["text"] == "👇"
    assert reply["automation"]["_require_inline_keyboard"] is True
    assert not list(tmp_path.iterdir())


def test_text_only_receipt_never_triggers_album_buttons():
    worker = SimpleNamespace(button_publisher=SimpleNamespace(send_text=AsyncMock()))
    try:
        asyncio.run(publish_album_buttons(worker, "dest", SimpleNamespace(id=21), {}))
    except ValueError:
        pass
    else:
        raise AssertionError("Expected missing album media to be rejected")
    worker.button_publisher.send_text.assert_not_awaited()



def test_album_without_valid_buttons_does_not_send_a_reply():
    worker = SimpleNamespace(
        button_publisher=SimpleNamespace(has_buttons=lambda _: False, send_text=AsyncMock()),
    )
    parent = SimpleNamespace(id=21, media=True)
    assert asyncio.run(publish_album_buttons(worker, "dest", parent, {})) is None
    worker.button_publisher.send_text.assert_not_awaited()

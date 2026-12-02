import asyncio
from types import SimpleNamespace

from telethon import types

from publication_translation import translate_publication


def test_translates_caption_and_buttons_preserving_links_and_utf16_formatting():
    entities = [
        types.MessageEntityBold(offset=3, length=3),
        types.MessageEntityTextUrl(offset=7, length=4, url="https://example.com/hidden"),
    ]
    button = {"text": "Comprar", "url": "https://example.com/destination", "row": 1}
    automation = {"translation_language": "en", "buttons": [button]}

    async def telegram(request):
        assert request.to_lang == "en"
        assert [part.text for part in request.text] == ["Olá", "Abra", "Comprar"]
        return SimpleNamespace(result=[
            SimpleNamespace(text=word) for word in ("Hello", "Open", "Buy")
        ])

    text, spans, outgoing = asyncio.run(translate_publication(
        telegram, "😀 Olá Abra https://example.com/a", entities, automation,
    ))
    assert text == "😀 Hello Open https://example.com/a"
    assert (spans[0].offset, spans[0].length) == (3, 5)
    assert (spans[1].offset, spans[1].length, spans[1].url) == (
        9, 4, "https://example.com/hidden",
    )
    assert outgoing["buttons"] == [{**button, "text": "Buy"}]
    assert automation["buttons"][0]["text"] == "Comprar"


def test_disabled_translation_skips_telegram_and_preserves_original():
    async def telegram(_):
        raise AssertionError("Translation should remain disabled")

    automation = {}
    original = ("Olá", [], automation)
    assert asyncio.run(translate_publication(telegram, *original)) == original


def test_incomplete_or_oversized_translation_keeps_whole_publication_original():
    automation = {"translation_language": "en"}
    original = ("Olá", [], automation)

    async def unavailable(_):
        raise OSError("Unavailable")

    async def oversized(_):
        return SimpleNamespace(result=[SimpleNamespace(text="Too long")])

    for telegram in (unavailable, oversized):
        assert asyncio.run(translate_publication(telegram, *original, limit=4)) == original


def test_recurring_publisher_translates_selected_variant_and_keyboard():
    from recurring_rich_text_addon import _current_item, _wrap_button_publisher

    async def telegram(request):
        assert request.to_lang == "es"
        assert [part.text for part in request.text] == ["Boa noite", "Comprar"]
        return SimpleNamespace(result=[
            SimpleNamespace(text="Buenas noches"),
            SimpleNamespace(text="Comprar ahora"),
        ])

    async def send(destination, text, entities, config):
        return destination, text, entities, config

    publisher = SimpleNamespace(send_text=send, send_file=send)
    worker = SimpleNamespace(client=telegram, button_publisher=publisher)
    _wrap_button_publisher(worker)
    task = {
        "translation_language": "es",
        "message_text": "Boa noite",
        "buttons": [{"text": "Comprar", "url": "https://example.com"}],
    }

    async def publish():
        token = _current_item.set(task)
        try:
            return await publisher.send_text("destination", task["message_text"], [], task)
        finally:
            _current_item.reset(token)

    destination, body, entities, config = asyncio.run(publish())
    assert destination == "destination"
    assert body == "Buenas noches"
    assert entities == []
    assert config["buttons"] == [{"text": "Comprar ahora", "url": "https://example.com"}]
    assert task["buttons"][0]["text"] == "Comprar"

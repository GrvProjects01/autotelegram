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


def test_markup_in_telegram_response_does_not_leak_into_buttons_or_rich_body():
    from telegram_buttons import TelegramButtonPublisher

    text = "😀 Olá mundo"
    spans = [
        types.MessageEntityBold(offset=3, length=9),
        types.MessageEntityItalic(offset=7, length=5),
        types.MessageEntityUnderline(offset=7, length=5),
    ]
    buttons = [
        {"text": "⭐ Acesso completo 🟢", "url": "https://example.com/full", "row": 0, "style": "success"},
        {"text": "🎁 Melhores grupos VIP", "url": "https://example.com/vip", "row": 1, "style": "danger"},
    ]
    config = {"translation_language": "en", "buttons": buttons}

    async def telegram(request):
        assert [part.text for part in request.text] == [
            "Olá", "mundo", "⭐ Acesso completo 🟢", "🎁 Melhores grupos VIP",
        ]
        return SimpleNamespace(result=[SimpleNamespace(text=value) for value in [
            "<b>Hello</b>", "<i>world</i>",
            "⭐ <b>GET FULL ACCESS</b> 🟢", "🎁 &lt;b&gt;THE BEST VIP GROUPS HERE&lt;/b&gt;",
        ]])

    body, entities, outgoing = asyncio.run(translate_publication(telegram, text, spans, config))
    assert body == "😀 Hello world"
    assert [(type(e), e.offset, e.length) for e in entities] == [
        (types.MessageEntityBold, 3, 11),
        (types.MessageEntityItalic, 9, 5),
        (types.MessageEntityUnderline, 9, 5),
    ]
    normalized = TelegramButtonPublisher.normalize_buttons(outgoing)
    assert [button["text"] for button in normalized] == ["⭐ Full Access 🟢", "🎁 VIP Groups"]
    assert [(b["url"], b["row"], b["style"]) for b in normalized] == [
        (b["url"], b["row"], b["style"]) for b in buttons
    ]


def test_retries_portuguese_heading_and_keeps_mixed_caption_formatting():
    heading = "🚨 𝗩𝗘𝗝𝗔 𝗢 𝗖𝗢𝗡𝗧𝗘Ú𝗗𝗢"
    text = heading + "\nAlready in English"
    heading_units = len(heading.encode("utf-16-le")) // 2
    entities = [
        types.MessageEntityBold(offset=0, length=heading_units),
        types.MessageEntityBlockquote(offset=heading_units + 1, length=18),
    ]
    calls = []

    async def telegram(request):
        parts = [part.text for part in request.text]
        calls.append(parts)
        values = parts if len(calls) == 1 else ["🚨 See the content"]
        return SimpleNamespace(result=[SimpleNamespace(text=value) for value in values])

    body, spans, _ = asyncio.run(translate_publication(
        telegram, text, entities, {"translation_language": "en"},
    ))
    assert calls == [["🚨 VEJA O CONTEÚDO", "Already in English"], ["🚨 veja o conteúdo"]]
    assert body == "🚨 SEE THE CONTENT\nAlready in English"
    assert isinstance(spans[0], types.MessageEntityBold)
    assert spans[0].length == len("🚨 SEE THE CONTENT".encode("utf-16-le")) // 2
    assert isinstance(spans[1], types.MessageEntityBlockquote)
    assert spans[1].offset == spans[0].length + 1


def test_telegram_batch_rejection_isolated_to_the_invalid_segment():
    from telethon.errors import BadRequestError

    calls = []

    async def telegram(request):
        values = [part.text for part in request.text]
        calls.append(values)
        if len(values) > 1 or values == ["Texto inválido"]:
            raise BadRequestError(request, "INPUT_TEXT_TOO_LONG")
        return SimpleNamespace(result=[SimpleNamespace(text="Good morning")])

    body, _, _ = asyncio.run(translate_publication(
        telegram, "Bom dia\nTexto inválido", [], {"translation_language": "en"},
    ))
    assert calls == [["Bom dia", "Texto inválido"], ["Bom dia"], ["Texto inválido"]]
    assert body == "Good morning\nTexto inválido"

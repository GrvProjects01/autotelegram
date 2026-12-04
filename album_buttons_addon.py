"""Publish bot albums before sending a reply with inline buttons."""

import shutil

from publication_translation import translate_publication
from strict_publication_router import _download_media_checked

_LINK_PROMPTS = {
    "en": "Open the links below.",
    "es": "Abre los enlaces de abajo.",
    "pt": "Acesse pelos botões abaixo.",
    "fr": "Ouvrez les liens ci-dessous.",
    "de": "Öffne die Links unten.",
    "it": "Apri i link qui sotto.",
}


async def publish_bot_album(worker, destination, messages, captions, entities, automation):
    publisher = worker.button_publisher
    bot = publisher._get_bot(automation)
    peer = await publisher._resolve_destination(bot, destination)
    downloads = []
    try:
        for message in messages:
            downloads.append(await _download_media_checked(worker, message, "album"))
        result = await bot["client"].send_file(
            peer,
            [path for _, path in downloads],
            caption=captions,
            formatting_entities=entities,
            parse_mode=None,
            supports_streaming=True,
        )
    finally:
        for directory, _ in downloads:
            shutil.rmtree(directory, ignore_errors=True)
    return result if isinstance(result, list) else [result]


async def publish_album_buttons(worker, destination, parent, automation):
    if not getattr(parent, "id", None) or not getattr(parent, "media", None):
        raise ValueError("O álbum não foi confirmado pelo Telegram")

    language = automation.get("translation_language")
    text = _LINK_PROMPTS.get(language, _LINK_PROMPTS["pt"])
    _, _, translated = await translate_publication(worker.client, "", [], automation)
    sent = await worker.button_publisher.send_text(
        destination_chat_id=destination,
        text=text,
        entities=[],
        automation={**translated, "_reply_to_message_id": parent.id},
    )
    await worker.remember_self_published(destination, sent.id)
    return sent
